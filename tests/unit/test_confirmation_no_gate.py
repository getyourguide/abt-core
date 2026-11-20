"""A confirmation-gated tool with no gate attached is denied unless the operator opts in."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.human_in_the_loop import HumanInTheLoopMiddleware, InterruptOnConfig
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from abt.contracts.confirmation import ConfirmationPolicy, current_confirmation_gate
from abt.infra.approvals.gate import AutoApproveGate
from abt.infra.approvals.resolve_interactive import resolve_interactive_interrupt
from abt.runtime.agent_spec import ToolConfirmationSpec
from abt.runtime.confirmation_settings import resolve_tool_confirmations


class _ToolCallingFakeModel(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> _ToolCallingFakeModel:
        return self


async def _drive(policy: ConfirmationPolicy | None) -> tuple[list[str], list[Any]]:
    """Run one gated tool call to completion through ``resolve_interactive_interrupt``."""
    executed: list[str] = []

    @tool
    def delete_records(table: str) -> str:
        """Delete every row of a table."""
        executed.append(table)
        return "deleted"

    model = _ToolCallingFakeModel(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": "delete_records", "args": {"table": "users"}, "id": "c1"}]),
                AIMessage(content="done"),
            ]
        )
    )
    agent = create_agent(
        model,
        [delete_records],
        middleware=[
            HumanInTheLoopMiddleware(
                interrupt_on={"delete_records": InterruptOnConfig(allowed_decisions=["approve", "reject"])}
            )
        ],
        checkpointer=InMemorySaver(),
    )
    # The attributes agent_factory stamps on a built agent; set by name to stay type-checker neutral.
    for attr, value in {
        "_abt_interrupt_on_names": frozenset({"delete_records"}),
        "_abt_tool_confirmations": {"delete_records": policy} if policy is not None else {},
        "_abt_agent_name": "ops",
    }.items():
        setattr(agent, attr, value)

    config = {"configurable": {"thread_id": "t1"}}
    async for _ in agent.astream({"messages": [("user", "wipe users")]}, config=config):
        pass
    resume = await resolve_interactive_interrupt(agent, checkpoint_configurable=config["configurable"])
    final: list[Any] = []
    async for chunk in agent.astream(resume, config=config):
        final.append(chunk)
    return executed, final


def _tool_messages(chunks: list[Any]) -> list[str]:
    out: list[str] = []
    for chunk in chunks:
        for update in chunk.values():
            for m in (update or {}).get("messages", []) if isinstance(update, dict) else []:
                if getattr(m, "type", "") == "tool":
                    out.append(str(m.content))
    return out


def test_policy_default_is_deny() -> None:
    assert ConfirmationPolicy().on_missing_gate == "deny"


def test_resolved_default_is_deny() -> None:
    resolved = resolve_tool_confirmations(
        agent_tool_confirmations={"delete_records": ToolConfirmationSpec(confirmation_required=True)},
        project_confirmation=None,
        confirmation_enabled=None,
        confirmation_approval_timeout=None,
        confirmation_on_approval_timeout=None,
        confirmation_on_missing_gate=None,
    )
    assert resolved["delete_records"].on_missing_gate == "deny"


@pytest.mark.asyncio
async def test_no_gate_denies_the_tool_and_says_how_to_opt_in() -> None:
    executed, chunks = await _drive(ConfirmationPolicy())
    assert executed == []
    (msg,) = _tool_messages(chunks)
    assert "delete_records" in msg
    assert "--yes" in msg
    assert "--bypass-approvals approve" in msg
    assert "on_missing_gate: approve" in msg


@pytest.mark.asyncio
async def test_unknown_policy_denies() -> None:
    executed, _ = await _drive(None)
    assert executed == []


@pytest.mark.asyncio
async def test_explicit_on_missing_gate_approve_still_runs_the_tool() -> None:
    executed, _ = await _drive(ConfirmationPolicy(on_missing_gate="approve"))
    assert executed == ["users"]


@pytest.mark.asyncio
async def test_bypass_gate_still_runs_the_tool() -> None:
    token = current_confirmation_gate.set(AutoApproveGate(source="test"))
    try:
        executed, _ = await _drive(ConfirmationPolicy())
    finally:
        current_confirmation_gate.reset(token)
    assert executed == ["users"]
