"""A workflow's confirmation gate must resolve off the first *agent*-kind node.

``nodes[0]`` is often a source/prompt/exposure node (e.g. fetching Slack thread context)
that runs before any agent — treating it as "entry" silently disables the approval gate
regardless of any agent's own ``approvals:`` frontmatter. The same resolver also backs the
pre-compile ``checkpoint.is_first_turn()`` peek for workflow dispatches (see
:mod:`abt.checkpoint.execute_context`), which is why it now lives in :mod:`abt.workflows`
instead of :mod:`abt.commands.dispatch_run.workflow_phase`.
"""

from __future__ import annotations

from abt.workflows import resolve_workflow_entry_node


def test_entry_node_is_the_first_agent_node_even_when_preceded_by_a_source_node() -> None:
    nodes = ["slack_thread", "investigate_dataops_alert", "data_ops_investigator"]
    node_kinds = {
        "slack_thread": "source",
        "investigate_dataops_alert": "prompt",
        "data_ops_investigator": "agent",
    }

    assert resolve_workflow_entry_node(nodes, node_kinds) == "data_ops_investigator"


def test_entry_node_is_nodes_zero_when_it_is_already_an_agent() -> None:
    nodes = ["data_ops_investigator", "slack_reply"]
    node_kinds = {"data_ops_investigator": "agent", "slack_reply": "exposure"}

    assert resolve_workflow_entry_node(nodes, node_kinds) == "data_ops_investigator"


def test_falls_back_to_nodes_zero_when_the_workflow_has_no_agent_node() -> None:
    nodes = ["slack_thread", "slack_reply"]
    node_kinds = {"slack_thread": "source", "slack_reply": "exposure"}

    assert resolve_workflow_entry_node(nodes, node_kinds) == "slack_thread"


def test_returns_none_for_an_empty_workflow() -> None:
    assert resolve_workflow_entry_node([], {}) is None
