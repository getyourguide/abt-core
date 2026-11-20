"""Regression test: a workflow node's own `subagents:` must survive workflow dispatch.

`run_workflow_dispatch` must wire every node's own `subagents:`/`activates:` tree. Without
`subagents`, `create_agent_from_config` never builds the `task` tool.

`tests/fixtures/workflow_project/agents/manager-subagents.md` (`subagents: [sub-a, sub-b]`) and
`tests/fixtures/workflow_project/workflows/incident_triage.yaml` (wires it as a bare workflow node via `edges:`)
are the fixtures for this.
This test exercises the real `run_workflow_dispatch` path (only the LLM call itself is
mocked) and asserts the built agent actually has a `task` tool bound.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langgraph.prebuilt.tool_node import ToolNode

from abt.artifacts import compile_manifest
from abt.commands.dispatch_run import run_manifest_workflow
from abt.core.components.stream_processor import StreamRunOutcome
from abt.profiles.models import ProfileTarget

_WORKFLOW_PROJECT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "workflow_project"
_PROFILE = ProfileTarget(
    type="anthropic",
    model_id="anthropic:claude-haiku-4-5-20251001",
    region="",
    temperature=0.0,
    max_tokens=100,
    credentials={"anthropic": {"api_key": "sk-test-dummy-not-a-real-key"}},
)


def _task_tool_names(agent: Any) -> set[str]:
    """Every tool name bound to *agent* across its ``ToolNode``s.

    LangGraph wraps each graph node in a ``PregelNode`` whose actual runnable lives on
    ``.bound`` — the ``ToolNode`` we want is there, not on the ``PregelNode`` itself.
    """
    graph_nodes = getattr(agent, "nodes", None)
    if not isinstance(graph_nodes, dict):
        return set()
    names: set[str] = set()
    for node in graph_nodes.values():
        bound = getattr(node, "bound", node)
        if isinstance(bound, ToolNode):
            names.update(bound.tools_by_name)
    return names


@pytest.mark.asyncio
async def test_workflow_node_subagents_survive_dispatch_and_get_a_task_tool() -> None:
    manifest = compile_manifest(_WORKFLOW_PROJECT)
    captured_agents: list[Any] = []

    async def _fake_stream(*args: Any, agent: Any, agent_name: str | None = None, **kwargs: Any) -> StreamRunOutcome:
        captured_agents.append(agent)
        return StreamRunOutcome(True, "", '{"severity": "low", "summary": "nothing broke"}', False, (), 0, 0)

    with patch("abt.core.components.stream_processor.run_agent_stream", side_effect=_fake_stream):
        result = await run_manifest_workflow(
            "incident_triage",
            manifest=manifest,
            project_root=str(_WORKFLOW_PROJECT),
            merged_template_vars={},
            providers_dir=_WORKFLOW_PROJECT / "providers",
            skip_sources=False,
            context_file=None,
            target=None,
            profiles_dir=None,
            workspace=None,
            final_response=False,
            show_llm_output=False,
            output_sink=None,
            mock_sources={"alert": "disk usage 95% on host db-07"},
            profile=_PROFILE,
            publish_profile_env=False,
        )

    assert result.ok, result.error
    assert len(captured_agents) == 1
    assert "task" in _task_tool_names(captured_agents[0])
