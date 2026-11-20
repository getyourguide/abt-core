from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from abt.commands.chat.sources import (
    edit_mocks_via_editor,
    resolve_typed_input,
    set_live,
    set_mock,
    source_table,
)
from abt.commands.chat.state import ChatSession
from abt.workflows.schema import PlainEdge


def _fake_manifest(sources_by_node: dict[str, list[str]], *, workflow_name: str = "p"):
    """Minimal stand-in exercising only what sources.py reads now: ``manifest.sources``
    (the known-source-name universe) and ``manifest.workflows[name].edges`` — a source is a
    workflow node, feeding its downstream agent node via a plain ``[source, agent]`` edge.
    """
    sources = {name: object() for names in sources_by_node.values() for name in names}
    edges = [PlainEdge(source=name, target=node) for node, names in sources_by_node.items() for name in names]
    workflows = {workflow_name: SimpleNamespace(edges=edges)}
    return SimpleNamespace(sources=sources, workflows=workflows)


def _fake_manifest_two_nodes():
    return _fake_manifest({"triage": ["ticket"], "detect": ["alert"]}, workflow_name="chat_multi_source")


def test_source_table_lists_every_node_source_as_mocked_and_empty() -> None:
    session = ChatSession(
        workflow="chat_multi_source",
        manifest=_fake_manifest_two_nodes(),
        thread_id="t",
        project_root=Path("."),
    )
    rows = source_table(session)

    assert sorted(rows) == sorted(
        [
            ("ticket", "triage", "mocked", "<empty>"),
            ("alert", "detect", "mocked", "<empty>"),
        ]
    )


def test_set_mock_rejects_unknown_source_name() -> None:
    session = ChatSession(
        workflow="chat_multi_source",
        manifest=_fake_manifest_two_nodes(),
        thread_id="t",
        project_root=Path("."),
    )
    with pytest.raises(ValueError, match="Unknown mock source"):
        set_mock(session, "tickett", "x")


def test_set_live_marks_only_named_source() -> None:
    session = ChatSession(
        workflow="chat_multi_source",
        manifest=_fake_manifest_two_nodes(),
        thread_id="t",
        project_root=Path("."),
    )
    set_live(session, "ticket")

    assert session.live == {"ticket"}


def test_edit_mocks_via_editor_round_trips_and_applies(tmp_path: Path) -> None:
    session = ChatSession(
        workflow="chat_multi_source",
        manifest=_fake_manifest_two_nodes(),
        thread_id="t",
        project_root=tmp_path,
    )
    edited = 'ticket: "Customer charged twice"\nalert: "disk usage 94%"\n'
    from unittest.mock import patch

    with patch("click.edit", return_value=edited):
        summary = edit_mocks_via_editor(session)

    assert session.mocks == {"ticket": "Customer charged twice", "alert": "disk usage 94%"}
    assert "2 sources updated" in summary


def test_edit_mocks_via_editor_keeps_previous_on_invalid_yaml(tmp_path: Path) -> None:
    session = ChatSession(
        workflow="chat_multi_source",
        manifest=_fake_manifest_two_nodes(),
        thread_id="t",
        project_root=tmp_path,
        mocks={"ticket": "kept"},
    )
    from unittest.mock import patch

    with patch("click.edit", return_value="not: [valid: yaml"):
        summary = edit_mocks_via_editor(session)

    assert session.mocks == {"ticket": "kept"}
    assert "parse error" in summary.lower()


def test_edit_mocks_via_editor_no_editor_raises() -> None:
    session = ChatSession(
        workflow="chat_multi_source",
        manifest=_fake_manifest_two_nodes(),
        thread_id="t",
        project_root=Path("."),
    )
    from unittest.mock import patch

    with patch("click.edit", return_value=None):
        with pytest.raises(RuntimeError, match="/source mock <name> <value>"):
            edit_mocks_via_editor(session)


def _session_with_sources(
    sources_by_node: dict[str, list[str]], *, pinned: frozenset[str] = frozenset()
) -> ChatSession:
    """ChatSession whose source universe is *sources_by_node* — each key is a downstream
    agent node, each value the list of source node names feeding it via a plain edge."""
    manifest = _fake_manifest(sources_by_node)
    return ChatSession(workflow="p", manifest=manifest, thread_id="t", project_root=Path("."), pinned=pinned)


def test_no_sources_routes_the_line_to_the_prompt() -> None:
    session = _session_with_sources({})
    assert resolve_typed_input(session, "what is my name?") == (None, "what is my name?")


def test_one_source_takes_the_whole_line_verbatim() -> None:
    session = _session_with_sources({"triage": ["ticket"]})
    assert resolve_typed_input(session, "hey, my name is alice!") == ("ticket", "hey, my name is alice!")


def test_one_source_does_not_split_a_payload_containing_a_colon() -> None:
    """A single-source workflow never parses <name>:, so a payload that happens to read
    like one arrives intact -- splitting it would silently truncate real Slack/Jira text."""
    session = _session_with_sources({"triage": ["ticket"]})
    assert resolve_typed_input(session, "note: deploy is broken") == ("ticket", "note: deploy is broken")


def test_all_sources_pinned_routes_the_line_to_the_prompt() -> None:
    """Pinning the only source leaves nothing to target, so typed text is a prompt --
    the same rule as a sourceless workflow, not a special case."""
    session = _session_with_sources({"triage": ["ticket"]}, pinned=frozenset({"ticket"}))
    assert resolve_typed_input(session, "why?") == (None, "why?")


def test_two_sources_require_a_name_prefix() -> None:
    session = _session_with_sources({"triage": ["ticket"], "detect": ["alert"]})
    assert resolve_typed_input(session, "alert: p2 latency spike") == ("alert", "p2 latency spike")


def test_two_sources_reject_a_bare_line_and_list_the_names() -> None:
    session = _session_with_sources({"triage": ["ticket"], "detect": ["alert"]})
    with pytest.raises(ValueError) as exc:
        resolve_typed_input(session, "p2 latency spike")
    assert "alert" in str(exc.value) and "ticket" in str(exc.value)


def test_two_sources_reject_an_unknown_name_prefix() -> None:
    session = _session_with_sources({"triage": ["ticket"], "detect": ["alert"]})
    with pytest.raises(ValueError):
        resolve_typed_input(session, "nope: hello")


def test_a_pinned_source_is_not_offered_as_a_target() -> None:
    """With one of two sources pinned, exactly one target remains -- so a bare line works
    again and the pinned name is not in the rotation."""
    session = _session_with_sources({"triage": ["ticket"], "detect": ["alert"]}, pinned=frozenset({"ticket"}))
    assert resolve_typed_input(session, "p2 latency spike") == ("alert", "p2 latency spike")
