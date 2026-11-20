"""Unit tests for standalone trigger compile-time validation."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.exceptions import ManifestError
from abt.triggers import discover_triggers


def _discover_one(tmp_path: Path, **trigger_fields: object) -> object:
    triggers_dir = tmp_path / "triggers"
    triggers_dir.mkdir(parents=True, exist_ok=True)
    body = {"name": "t", **trigger_fields}
    (triggers_dir / "t.yaml").write_text(yaml.safe_dump(body), encoding="utf-8")
    resources = discover_triggers(triggers_dir, project_name="p", project_root=tmp_path)
    return resources["t"]


def test_valid_trigger_passes(tmp_path: Path) -> None:
    result = _discover_one(tmp_path, type="slack", config={"channel_ids": ["C1"]})
    assert result.type == "slack"
    assert result.config == {"channel_ids": ["C1"]}


def test_trigger_no_type_raises(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="missing required 'type'"):
        _discover_one(tmp_path, config={})


def test_trigger_empty_type_raises(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="missing required 'type'"):
        _discover_one(tmp_path, type="")


def test_slack_ignore_bots_and_ignore_humans_both_true_raises(tmp_path: Path) -> None:
    """A conflicting Slack filter fails at discovery (abt compile), not just at watch-start."""
    with pytest.raises(ManifestError, match="ignore_bots.*ignore_humans"):
        _discover_one(tmp_path, type="slack", filter={"ignore_bots": True, "ignore_humans": True})


def test_slack_ignore_users_malformed_entry_raises(tmp_path: Path) -> None:
    """A {id, events} entry missing 'events' fails at discovery."""
    with pytest.raises(ManifestError, match="ignore_users entry"):
        _discover_one(tmp_path, type="slack", filter={"ignore_users": [{"id": "U1"}]})


def test_slack_ignore_users_unknown_key_raises(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="unknown key"):
        _discover_one(
            tmp_path,
            type="slack",
            filter={"ignore_users": [{"id": "U1", "events": ["message"], "user": "U1"}]},
        )


def test_slack_ignore_users_mixed_plain_and_scoped_passes(tmp_path: Path) -> None:
    result = _discover_one(
        tmp_path,
        type="slack",
        filter={"ignore_users": ["U1", {"id": "U2", "events": ["message"]}]},
    )
    assert result.filter["ignore_users"] == ["U1", {"id": "U2", "events": ["message"]}]


def test_slack_scoped_ignore_humans_leaving_reaction_added_open_passes(tmp_path: Path) -> None:
    """ignore_bots: false + ignore_humans scoped to message/thread_reply doesn't drop
    every event the trigger watches, since reaction_added is left open."""
    result = _discover_one(
        tmp_path,
        type="slack",
        config={"events": ["message", "thread_reply", "reaction_added"]},
        filter={"ignore_bots": False, "ignore_humans": {"events": ["message", "thread_reply"]}},
    )
    assert result.filter["ignore_humans"] == {"events": ["message", "thread_reply"]}


def test_slack_scoped_ignore_humans_covering_all_watched_events_raises(tmp_path: Path) -> None:
    """Scoping doesn't save a config from the "never fires" check if the scoped
    events happen to cover every event type the trigger actually watches."""
    with pytest.raises(ManifestError, match="never fire"):
        _discover_one(
            tmp_path,
            type="slack",
            config={"events": ["message", "thread_reply"]},
            filter={"ignore_bots": True, "ignore_humans": {"events": ["message", "thread_reply"]}},
        )


def test_slack_scoped_ignore_humans_covering_default_events_raises(tmp_path: Path) -> None:
    """No explicit config.events + scoped mappings covering the *real* runtime
    default ({message, thread_reply}) must still be caught as "never fires" —
    regression test for a compile-time fallback that must match SlackBoltEventSource's actual
    two-event default rather than assume all four event types are watched."""
    with pytest.raises(ManifestError, match="never fire"):
        _discover_one(
            tmp_path,
            type="slack",
            filter={"ignore_bots": True, "ignore_humans": {"events": ["message", "thread_reply"]}},
        )


def test_slack_ignore_humans_malformed_value_raises(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="ignore_humans"):
        _discover_one(tmp_path, type="slack", filter={"ignore_humans": "yes"})


def test_slack_ignore_bots_scoped_mapping_unknown_key_raises(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="unknown key"):
        _discover_one(
            tmp_path,
            type="slack",
            filter={"ignore_bots": {"events": ["message"], "users": ["U1"]}},
        )


def test_slack_ignore_bots_scoped_mapping_missing_events_raises(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="ignore_bots"):
        _discover_one(tmp_path, type="slack", filter={"ignore_bots": {}})
