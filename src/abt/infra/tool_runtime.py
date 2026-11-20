"""Tool-body runtime policy — caps the tool invocation itself, nothing else.

This module deliberately lives next to :mod:`abt.contracts.confirmation` but
holds a *separate* dataclass.  Two orthogonal concepts, two types:

- :class:`abt.contracts.confirmation.ConfirmationPolicy` — human-in-the-loop:
  "does this tool need approval, and how long may the human take?".
- :class:`ToolRuntimePolicy` — tool runtime: "once the tool actually
  runs (with or without approval), what's its budget?".

Keeping them as independent types is the type-level choke point that
makes the invariant "approval-wait time is never counted against tool
execution" enforceable by construction — no field on this class knows
anything about gates, and no field on ``ConfirmationPolicy`` knows
anything about execution.  Add new runtime knobs here (retries, max
concurrency, …) without touching the confirmation layer.

Only depends on stdlib so it is safe to import from any layer.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolRuntimePolicy:
    """Resolved per-tool runtime caps — execution-time budget and, in
    future, retries / concurrency.

    :attr:`execution_timeout` measures *only* the tool body itself — the
    clock starts when ``ToolRuntimeCapMiddleware`` hands control to the underlying
    tool and stops when the tool returns.  Approval-wait time (when the
    same tool also sits behind a confirmation gate) is excluded by
    construction because the middleware invokes the gate *before*
    starting this clock.  ``None`` means "no per-tool cap at this layer";
    the whole-agent timeouts (``graceful_timeout_seconds`` for synthesis,
    ``hard_timeout_seconds`` for stream kill) still apply.
    """

    #: Seconds the tool body may run before the wrapper cancels it and
    #: returns a terminal ``[ABT_EXECUTION_TIMEOUT]`` ``ToolMessage``.
    #: ``None`` = no cap.
    execution_timeout: float | None = None


__all__ = ["ToolRuntimePolicy"]
