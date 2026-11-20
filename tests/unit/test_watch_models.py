"""Unit tests for abt.watch.models — TriggerEvent resolution, TriggerConfig, DispatchRequest."""

from __future__ import annotations

import pytest

from abt.exceptions import AbtError
from abt.watch.models import DispatchRequest, TriggerConfig, TriggerEvent


class TestTriggerEventResolveVars:
    def test_basic_substitution(self):
        event = TriggerEvent(
            source_type="slack",
            event_type="message",
            scope_id="C123",
            thread_id="1234.5678",
        )
        result = event.resolve_vars({"channel_id": "{{ event.scope_id }}", "ts": "{{ event.thread_id }}"})
        assert result == {"channel_id": "C123", "ts": "1234.5678"}

    def test_missing_field_resolves_to_empty(self):
        event = TriggerEvent(source_type="slack", event_type="message")
        result = event.resolve_vars({"ch": "{{ event.scope_id }}"})
        assert result == {"ch": ""}

    def test_literal_passthrough(self):
        event = TriggerEvent(source_type="slack", event_type="message")
        result = event.resolve_vars({"key": "literal_value"})
        assert result == {"key": "literal_value"}

    def test_dotted_raw_access(self):
        event = TriggerEvent(
            source_type="jira",
            event_type="issue_created",
            raw={"issue": {"key": "PROJ-42", "fields": {"summary": "bug"}}},
        )
        result = event.resolve_vars(
            {
                "issue_key": "{{ event.raw.issue.key }}",
                "summary": "{{ event.raw.issue.fields.summary }}",
            }
        )
        assert result == {"issue_key": "PROJ-42", "summary": "bug"}

    def test_dotted_missing_path_resolves_empty(self):
        event = TriggerEvent(
            source_type="github",
            event_type="pr_opened",
            raw={"pull_request": {"number": 123}},
        )
        result = event.resolve_vars({"x": "{{ event.raw.nonexistent.deep.path }}"})
        assert result == {"x": ""}

    def test_multiple_placeholders_in_one_template(self):
        event = TriggerEvent(
            source_type="slack",
            event_type="message",
            scope_id="C1",
            user_id="U99",
        )
        result = event.resolve_vars({"combo": "{{ event.scope_id }}/{{ event.user_id }}"})
        assert result == {"combo": "C1/U99"}

    def test_whitespace_tolerance(self):
        event = TriggerEvent(source_type="slack", event_type="message", text="hello")
        result = event.resolve_vars({"t": "{{event.text}}", "t2": "{{  event.text  }}"})
        assert result == {"t": "hello", "t2": "hello"}

    def test_event_id_substitution(self):
        event = TriggerEvent(source_type="slack", event_type="message", event_id="100.0")
        result = event.resolve_vars({"id": "{{ event.event_id }}"})
        assert result == {"id": "100.0"}

    def test_event_id_missing_resolves_to_empty(self):
        event = TriggerEvent(source_type="slack", event_type="message")
        result = event.resolve_vars({"id": "{{ event.event_id }}"})
        assert result == {"id": ""}


class TestTriggerConfig:
    def test_defaults(self):
        cfg = TriggerConfig()
        assert cfg.name == ""
        assert cfg.type == ""
        assert cfg.credentials is None
        assert cfg.config == {}
        assert cfg.filter == {}
        assert cfg.vars == {}

    def test_from_dict(self):
        cfg = TriggerConfig(
            name="team_slack",
            type="slack",
            credentials="slack",
            config={"channel_ids": ["C1"]},
            filter={"ignore_bots": True},
            vars={"ch": "{{ event.scope_id }}"},
        )
        assert cfg.type == "slack"
        assert cfg.config["channel_ids"] == ["C1"]


class TestDispatchRequest:
    """The choke point contract between the trigger plane and execution plane."""

    def test_defaults(self):
        req = DispatchRequest(selector="wf1")
        assert req.vars == {}
        assert req.dedup_key == ""
        assert req.event == {}

    def test_to_wire_round_trip(self):
        req = DispatchRequest(
            selector="wf1",
            vars={"channel_id": "C1"},
            dedup_key="slack:C1:ts1",
            event={"source_type": "slack", "channel_id": "C1"},
        )
        wire = req.to_wire()
        assert wire["v"] == 1
        restored = DispatchRequest.from_wire(wire)
        assert restored == req

    def test_from_wire_tolerates_unknown_keys(self):
        """A future producer adding a field must not break an older consumer."""
        wire = {
            "v": 1,
            "selector": "wf1",
            "vars": {"a": "b"},
            "dedup_key": "k1",
            "event": {"x": 1},
            "future_field": "ignored",
        }
        req = DispatchRequest.from_wire(wire)
        assert req.selector == "wf1"
        assert req.vars == {"a": "b"}
        assert req.dedup_key == "k1"
        assert req.event == {"x": 1}

    def test_from_wire_tolerates_missing_optional_keys(self):
        """An older producer (or a hand-crafted test frame) missing optional fields degrades to defaults."""
        req = DispatchRequest.from_wire({"selector": "wf1"})
        assert req.selector == "wf1"
        assert req.vars == {}
        assert req.dedup_key == ""
        assert req.event == {}

    def test_progress_round_trips_through_the_wire(self):
        req = DispatchRequest(selector="wf1", progress={"credentials": "slack", "status": True, "reaction": "eyes"})
        assert DispatchRequest.from_wire(req.to_wire()) == req

    def test_wire_without_progress_has_no_progress_key(self):
        """Non-Slack and progress-off messages must stay byte-identical to what older consumers expect."""
        assert "progress" not in DispatchRequest(selector="wf1").to_wire()

    @pytest.mark.parametrize("junk", ["yes", 1, ["a"], True])
    def test_from_wire_drops_a_non_dict_progress(self, junk):
        """A cosmetic field must never make a real job undeliverable."""
        assert DispatchRequest.from_wire({"selector": "wf1", "progress": junk}).progress is None

    def test_from_wire_missing_selector_raises_typed_error(self):
        """A malformed/missing selector must never silently mis-dispatch (or dispatch nothing) —
        it's rejected loudly with a typed, greppable error code."""
        with pytest.raises(AbtError, match="selector") as exc_info:
            DispatchRequest.from_wire({"vars": {"a": "b"}})
        assert exc_info.value.code == "E_DISPATCH_REQUEST_INVALID"

    def test_from_wire_empty_selector_raises_typed_error(self):
        with pytest.raises(AbtError) as exc_info:
            DispatchRequest.from_wire({"selector": "   "})
        assert exc_info.value.code == "E_DISPATCH_REQUEST_INVALID"

    def test_from_wire_non_string_selector_raises_typed_error(self):
        with pytest.raises(AbtError) as exc_info:
            DispatchRequest.from_wire({"selector": 123})
        assert exc_info.value.code == "E_DISPATCH_REQUEST_INVALID"
