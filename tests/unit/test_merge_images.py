"""Unit tests for `_merge_images` — routes each source's images only to its own consumers."""

from __future__ import annotations

from abt.core.orchestrator.workflow_executor.execute import _merge_images
from abt.core.orchestrator.workflow_executor.state_machine import _NodeInvocation
from abt.infra.llm.image_support import ImageAttachment

_IMG_A = ImageAttachment(data=b"a", media_type="image/png")
_IMG_B = ImageAttachment(data=b"b", media_type="image/png")


def _inv(node: str, predecessors: tuple[str, ...]) -> _NodeInvocation:
    return _NodeInvocation(node=node, predecessors=predecessors, iteration=1)


def test_entry_node_gets_cli_images():
    inv = _inv("agent", predecessors=())
    assert _merge_images([_IMG_A], None, inv) == [_IMG_A]


def test_non_entry_node_does_not_get_cli_images():
    inv = _inv("agent2", predecessors=("agent1",))
    assert _merge_images([_IMG_A], None, inv) is None


def test_agent_gets_only_its_own_source_images():
    by_node = {"jira_source": [_IMG_A], "slack_source": [_IMG_B]}
    inv = _inv("agent", predecessors=("slack_source",))
    assert _merge_images(None, by_node, inv) == [_IMG_B]


def test_parallel_branches_do_not_leak_images_across_sources():
    """Two agents, each fed by its own image-bearing source, must not see each other's images."""
    by_node = {"jira_source": [_IMG_A], "slack_source": [_IMG_B]}
    jira_agent = _inv("jira_agent", predecessors=("jira_source",))
    slack_agent = _inv("slack_agent", predecessors=("slack_source",))
    assert _merge_images(None, by_node, jira_agent) == [_IMG_A]
    assert _merge_images(None, by_node, slack_agent) == [_IMG_B]


def test_downstream_agent_does_not_reinherit_upstream_agents_source_images():
    by_node = {"slack_source": [_IMG_A]}
    downstream = _inv("second_agent", predecessors=("first_agent",))
    assert _merge_images(None, by_node, downstream) is None


def test_no_images_returns_none():
    inv = _inv("agent", predecessors=())
    assert _merge_images(None, None, inv) is None
    assert _merge_images([], {}, inv) is None
