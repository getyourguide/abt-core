"""Tests for ``list_project`` / ``--agent`` wiring filter."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.commands.list import AgentWiringView, list_project

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_TYPE_SMOKE = Path(__file__).resolve().parents[2] / "tests/fixtures/stress_project"


@pytest.fixture(autouse=True)
def _clear_workspace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def test_list_project_workflow_only() -> None:
    inv = list_project(_TYPE_SMOKE, filter_agent="e2e-slack-investigator")
    assert isinstance(inv, AgentWiringView)
    assert inv.agent == "e2e-slack-investigator"
    assert inv.retrievers == ("web_context",)


def test_list_project_workflow_and_tag_intersection() -> None:
    inv = list_project(_TYPE_SMOKE, list_selector="tag:e2e", filter_agent="e2e-slack-investigator")
    assert isinstance(inv, AgentWiringView)
    assert inv.agent == "e2e-slack-investigator"


def test_list_project_workflow_and_select_empty_intersection_raises() -> None:
    with pytest.raises(ValueError, match="combined"):
        list_project(_TYPE_SMOKE, list_selector="model-leaf", filter_agent="e2e-slack-investigator")


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_list_project_rejects_router_workflow_cleanly() -> None:
    """A router-mode agent has no single agent/prompts pair to show — must fail with a
    clear message, not crash trying to look up an empty agent name in the manifest."""
    with pytest.raises(ValueError, match="router"):
        list_project(_TYPE_SMOKE, filter_agent="router_dispatch_smoke")


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_list_project_tags_with_workflow_raises() -> None:
    with pytest.raises(ValueError, match="Cannot combine --tags"):
        list_project(_TYPE_SMOKE, by_tags=True, filter_agent="investigate_alert")
