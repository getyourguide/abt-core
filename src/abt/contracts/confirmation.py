"""Confirmation gate contract — shared types for human-in-the-loop tool approval.

Depends only on stdlib so it can be imported from any layer.  All concrete gate
implementations (CLI TTY, SSE, Slack, Jira…) live in their respective packages
and implement :class:`ConfirmationGate`.

The active gate for a run is bound via :data:`current_confirmation_gate` (a
ContextVar) before streaming starts, so every nested subagent middleware can
resolve the same gate at tool-call time without a direct dependency on the caller.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass(frozen=True)
class ConfirmationRequest:
    """Data emitted to a gate when a tool call requires human approval."""

    request_id: str
    #: Origin surface — extensible so future surfaces (exposures, workflows) can route differently.
    source: Literal["tool_call", "exposure", "workflow"] = "tool_call"
    agent_name: str = ""
    tool_name: str = ""
    tool_args: dict[str, Any] = field(default_factory=dict)
    #: Free-form metadata for surface-specific UX (e.g. Slack thread_ts, Jira issue key).
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConfirmationDecision:
    """Gate response to a :class:`ConfirmationRequest`."""

    approved: bool
    reason: str = ""


@dataclass(frozen=True)
class ConfirmationPolicy:
    """Resolved per-tool *confirmation* policy — human-in-the-loop only.

    Scope is deliberately narrow: this class answers "does a human need to
    approve this tool, and how long can they take?".  The orthogonal
    question of "how long may the tool body itself run once it's invoked"
    belongs to :class:`abt.infra.tool_runtime.ToolRuntimePolicy`; keeping
    the two as separate types enforces the invariant at the type level —
    you cannot accidentally conflate approval-wait wall-clock with tool
    execution wall-clock by editing this dataclass.

    :attr:`approval_timeout` caps only the human wait.  For
    :class:`ExternalApprovalGate` (Slack / Jira / …) it is enforced at
    resume-dispatch time against ``now - row.created_at`` and auto-denies
    a stale row.  For in-process gates (CLI TTY, web chat) it is the
    :func:`asyncio.wait_for` budget around :meth:`ConfirmationGate.request`.
    """

    #: Seconds the confirmation gate may block waiting for a human decision;
    #: ``None`` = wait forever.  Never includes tool-invocation wall-clock —
    #: that is :attr:`abt.infra.tool_runtime.ToolRuntimePolicy.execution_timeout`.
    approval_timeout: float | None = None
    #: What to do when :attr:`approval_timeout` elapses.
    on_approval_timeout: Literal["deny", "approve"] = "deny"
    #: Fail closed: with no gate attached (headless run, SDK, workflow without ``approvals:``) a gated tool is denied.
    on_missing_gate: Literal["deny", "approve", "raise"] = "deny"


@runtime_checkable
class ConfirmationGate(Protocol):
    """Surface-specific confirmation gate (CLI TTY, SSE web UI, Slack, Jira, …).

    Implementors block in ``request()`` until the human responds or a timeout fires.
    All gates are consulted by :class:`_WrappedTool` at tool-call time
    (:func:`make_wrapped_tools` — single active gating path).
    """

    async def request(self, req: ConfirmationRequest) -> ConfirmationDecision:
        """Request a human decision; block until resolved."""
        ...


#: Bound by ``run_agent`` before streaming so every nested subagent middleware resolves the
#: same gate at tool-call time, even though subagent runnables are compiled before the run starts.
current_confirmation_gate: contextvars.ContextVar[ConfirmationGate | None] = contextvars.ContextVar(
    "abt_current_confirmation_gate", default=None
)


__all__ = [
    "ConfirmationDecision",
    "ConfirmationGate",
    "ConfirmationPolicy",
    "ConfirmationRequest",
    "current_confirmation_gate",
]
