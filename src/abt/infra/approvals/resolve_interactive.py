"""Resolve a paused HITL interrupt in-process — CLI TTY, serve-API SSE, and
bypass modes don't need Slack/Jira's "post now, resume on a later dispatch"
dance, so they resolve synchronously right where the pause happened.
"""

from __future__ import annotations

from typing import Any

from abt.log import get_logger

log = get_logger(__name__)


#: Names every existing opt-in so a denied run is fixable from the message alone.
_NO_GATE_DENIED = (
    "Tool {tool!r} requires confirmation and no confirmation gate is attached, so the call was denied. "
    "To allow it: pass --yes to `abt run` (SDK: auto_approve_tools=True), pass --bypass-approvals approve to "
    "`abt dispatch` (or set ABT_BYPASS_APPROVALS=approve), or set on_missing_gate: approve on the tool or "
    "under config.confirmation.defaults."
)


class InterruptBubblesUp(Exception):
    """Raised when the live interrupt must be left paused for a later dispatch."""


async def resolve_interactive_interrupt(agent: Any, *, checkpoint_configurable: dict[str, Any]) -> Any:
    """Return a ``Command(resume=...)`` for the live interrupt, or raise :exc:`InterruptBubblesUp`.

    Branches on the active gate (:data:`abt.contracts.confirmation.current_confirmation_gate`):

    - ``ExternalApprovalGate`` (Slack/Jira) → bubble up, nothing to resolve here.
    - Any other bound gate (bypass, CLI TTY, serve-API SSE) → resolve each
      member via ``gate.request(...)``, bounded by the tool's own
      ``approval_timeout``/``on_approval_timeout``.
    - No gate bound → each member falls back to its tool's ``on_missing_gate``
      policy (``deny`` by default, ``approve``/``raise`` on opt-in).
    """
    import asyncio

    from langchain.agents.middleware.human_in_the_loop import (
        ApproveDecision,
        HITLResponse,
        RejectDecision,
    )
    from langgraph.types import Command

    from abt.contracts.confirmation import ConfirmationRequest, current_confirmation_gate
    from abt.infra.approvals.gate import ExternalApprovalGate, extract_pending_batch

    gate = current_confirmation_gate.get()
    if isinstance(gate, ExternalApprovalGate):
        raise InterruptBubblesUp

    interrupt_on_names = getattr(agent, "_abt_interrupt_on_names", None) or frozenset()
    tool_confirmations = getattr(agent, "_abt_tool_confirmations", None) or {}
    agent_name = getattr(agent, "_abt_agent_name", None) or ""
    batch = await extract_pending_batch(
        agent, checkpoint_configurable=checkpoint_configurable, interrupt_on_names=interrupt_on_names
    )
    if batch is None:
        raise InterruptBubblesUp

    def _approve_or_reject(*, approved: bool, message: str) -> Any:
        return ApproveDecision(type="approve") if approved else RejectDecision(type="reject", message=message)

    decisions: list[Any] = []
    if gate is not None:
        for member in batch.members:
            policy = tool_confirmations.get(member.tool_name)
            req = ConfirmationRequest(
                request_id=member.tool_call_id,
                source="tool_call",
                agent_name=agent_name,
                tool_name=member.tool_name,
                tool_args=member.tool_args,
            )
            try:
                decision = await asyncio.wait_for(
                    gate.request(req), timeout=policy.approval_timeout if policy is not None else None
                )
            except TimeoutError:
                approved = policy is not None and policy.on_approval_timeout == "approve"
                decisions.append(_approve_or_reject(approved=approved, message="timeout"))
                continue
            decisions.append(
                _approve_or_reject(approved=decision.approved, message=decision.reason or "denied by user")
            )
    else:
        for member in batch.members:
            policy = tool_confirmations.get(member.tool_name)
            on_missing_gate = policy.on_missing_gate if policy is not None else "deny"
            if on_missing_gate == "raise":
                raise RuntimeError(
                    f"Tool {member.tool_name!r} requires confirmation but no confirmation gate is attached."
                )
            approved = on_missing_gate == "approve"
            log.warning(
                "[approvals] interrupt_id=%s tool=%r: no confirmation gate attached — %s (on_missing_gate=%s).",
                batch.interrupt_id,
                member.tool_name,
                "approving" if approved else "denying",
                on_missing_gate,
            )
            decisions.append(
                _approve_or_reject(approved=approved, message=_NO_GATE_DENIED.format(tool=member.tool_name))
            )

    return Command(resume=HITLResponse(decisions=decisions))


__all__ = ["InterruptBubblesUp", "resolve_interactive_interrupt"]
