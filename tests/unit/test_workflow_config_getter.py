"""``_workflow_config_getter``: nodes resolve under the workflow's guardrail layer, and only while resolving."""

from __future__ import annotations

from typing import Any

import pytest

from abt.commands.dispatch_run.workflow_phase import _workflow_config_getter
from abt.runtime.effective_config import GuardrailContext, get_guardrail_context, guardrail_context_scope
from abt.workflows import WorkflowResource


def _workflow(scope: str | None) -> WorkflowResource:
    return WorkflowResource(unique_id="workflow.p.p", name="p", token_budget_scope=scope, source_path="p.yaml")


async def _probe(name: str, **kwargs: Any) -> Any:
    ctx = get_guardrail_context()
    return (name, kwargs, ctx.token_budget_scope if ctx else None)


def test_a_workflow_without_the_key_gets_the_original_callable() -> None:
    assert _workflow_config_getter(_workflow(None), _probe) is _probe


@pytest.mark.asyncio
async def test_nodes_resolve_under_the_workflows_scope_and_keep_their_kwargs() -> None:
    getter = _workflow_config_getter(_workflow("thread"), _probe)
    assert await getter("node-a", run_results_dir="rr") == ("node-a", {"run_results_dir": "rr"}, "thread")


@pytest.mark.asyncio
async def test_the_scope_does_not_leak_past_the_call() -> None:
    await _workflow_config_getter(_workflow("thread"), _probe)("node-a")
    assert get_guardrail_context() is None


@pytest.mark.asyncio
async def test_an_ambient_guardrail_context_is_extended_not_replaced() -> None:
    seen: list[GuardrailContext | None] = []

    async def probe(name: str, **kwargs: Any) -> None:
        seen.append(get_guardrail_context())

    getter = _workflow_config_getter(_workflow("run"), probe)
    with guardrail_context_scope(GuardrailContext(agent_name="entry", entry_middleware=[{"x": {}}])):
        await getter("node-a")
        assert get_guardrail_context() == GuardrailContext(agent_name="entry", entry_middleware=[{"x": {}}])
    assert seen == [GuardrailContext(agent_name="entry", entry_middleware=[{"x": {}}], token_budget_scope="run")]


async def _stage_probe(name: str, **kwargs: Any) -> tuple[str, bool]:
    ctx = get_guardrail_context()
    return (name, bool(ctx and ctx.downstream_stage))


@pytest.mark.asyncio
async def test_only_the_downstream_nodes_resolve_as_a_later_stage() -> None:
    getter = _workflow_config_getter(_workflow(None), _stage_probe, downstream=frozenset({"formatter"}))
    assert await getter("analyst") == ("analyst", False)
    assert await getter("formatter") == ("formatter", True)


def test_a_workflow_with_no_downstream_nodes_and_no_scope_gets_the_original_callable() -> None:
    assert _workflow_config_getter(_workflow(None), _probe, downstream=frozenset()) is _probe


@pytest.mark.asyncio
async def test_a_workflow_without_a_scope_leaves_the_ambient_scope_alone() -> None:
    getter = _workflow_config_getter(_workflow(None), _probe, downstream=frozenset({"formatter"}))
    with guardrail_context_scope(GuardrailContext(token_budget_scope="outer")):
        assert await getter("formatter") == ("formatter", {}, "outer")
