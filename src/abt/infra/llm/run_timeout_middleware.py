"""Graceful wall-clock timeout middleware for the abt agent loop.

When ``graceful_timeout_seconds`` elapses, injects a synthesis ``HumanMessage`` so the
model can produce a final answer, then tags the run with ``abt_run_warning: "timeout"``
and jumps to the graph end.  Complements the stream-layer ``asyncio.wait_for`` hard cap
(``hard_timeout_seconds``) configured on the parent orchestrator stream.

When ``synthesis_model`` is configured, synthesis is delegated to
:func:`~abt.infra.llm.synthesis.invoke_synthesis` (the shared choke point) instead of
letting the executor handle the final turn.

Per-run progress (``run_timeout_started_at``/``run_timeout_synthesis_requested``) lives in
graph *state*, not a ``ContextVar``. LangGraph's Pregel executor runs each middleware hook
invocation in its own copied ``contextvars.Context`` (confirmed by direct reproduction: a
``ContextVar.set()`` in ``abefore_model`` was invisible to ``after_model``/``aafter_model``
on the very next step of the *same* run, not just the next turn). A previous revision used
a ``ContextVar``-backed dataclass here (the same pattern as the other middlewares), and it
silently never fired ``after_model``'s exit on the async path: ``synthesis_requested``
reverted to its default every time. Graph state, by contrast, is threaded through every
step by LangGraph itself — that's what state *is* — so it survives intra-run hop-to-hop
correctly. But every abt run also gets a real checkpointer by default, so state, unlike a
``ContextVar``, *can* survive past the run it was written in — ``before_agent``/
``abefore_agent`` explicitly reset both fields on every fresh entry from a long-lived
thread's checkpoint, or a stale flag from an earlier, already-completed turn would leak
into a new one.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, NotRequired, override

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import HumanMessage

from abt.infra.llm.constants import ABT_RUN_WARNING_TIMEOUT
from abt.infra.llm.run_stop import SYNTHESIS_TRIGGER, stop_updates
from abt.infra.llm.synthesis import SynthesisSettings, invoke_synthesis
from abt.log import get_logger

logger = get_logger(__name__)


def graceful_budget_remaining(state: Any, graceful_timeout_seconds: float | None) -> float | None:
    """Seconds left before the graceful deadline, or ``None`` when no run clock is ticking.

    The clock lives in graph state (see the module docstring), so anything running inside a step — such as a
    tool wrapper that only sees ``request.state`` — reads the same value :class:`RunTimeoutMiddleware` writes.
    """
    started_at = state.get("run_timeout_started_at") if state else None
    if graceful_timeout_seconds is None or started_at is None:
        return None
    return graceful_timeout_seconds - (time.time() - started_at)


_SYNTHESIS_PROMPT = (
    "[run_timeout] Stop calling tools. Using only evidence already in this conversation, "
    "produce your best final summary or structured answer now. Do not mention this notice."
)


@dataclass(frozen=True)
class RunTimeoutSettings:
    """Resolved graceful timeout options (attached to :class:`~abt.runtime.AgentConfig`)."""

    graceful_timeout_seconds: float
    synthesis: SynthesisSettings | None = None


class _RunTimeoutState(AgentState):
    """Private per-run fields merged into the compiled graph's state schema."""

    run_timeout_started_at: NotRequired[Annotated[float | None, PrivateStateAttr]]
    run_timeout_synthesis_requested: NotRequired[Annotated[bool, PrivateStateAttr]]


class RunTimeoutMiddleware(AgentMiddleware):
    """Requests a synthesis turn when the graceful wall-clock budget is exhausted."""

    state_schema = _RunTimeoutState

    def __init__(
        self,
        graceful_timeout_seconds: float,
        *,
        synthesis_model_factory: Callable[[], Any] | None = None,
        synthesis_settings: SynthesisSettings | None = None,
        output_schema: type | None = None,
    ) -> None:
        super().__init__()
        if graceful_timeout_seconds <= 0 or not math.isfinite(graceful_timeout_seconds):
            raise ValueError(
                f"graceful_timeout_seconds must be a positive finite number, got {graceful_timeout_seconds}"
            )
        self.graceful_timeout_seconds = float(graceful_timeout_seconds)
        self._synthesis_model_factory = synthesis_model_factory
        self._synthesis_settings = synthesis_settings
        self._output_schema = output_schema

    @override
    def before_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        # Every abt run gets a real checkpointer by default (memory/sqlite/bedrock_agentcore
        # — see create_agent_from_config), so graph state, unlike the ContextVar it replaced,
        # CAN survive past this run: a long-lived thread's prior checkpoint may still carry a
        # stale `run_timeout_started_at`/`run_timeout_synthesis_requested` from an earlier,
        # already-completed turn. Without a reset, a brand new, unrelated turn on the same
        # thread could inherit an already-tripped timeout. `before_agent` runs once on every
        # fresh entry from START (a genuine resume via `Command(resume=...)` skips it — no
        # reset needed there, since it's the same run continuing, and `time.time()` — wall
        # clock, not `time.monotonic()` — stays meaningful even if that resume lands in a
        # new process), so resetting here reproduces the correct half of the ContextVar
        # design without reintroducing the bug it also had.
        return {"run_timeout_started_at": None, "run_timeout_synthesis_requested": False}

    @override
    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        started_at = state.get("run_timeout_started_at")
        if started_at is None:
            started_at = time.time()
            updates["run_timeout_started_at"] = started_at
        if state.get("run_timeout_synthesis_requested"):
            return updates or None
        elapsed = time.time() - started_at
        if elapsed < self.graceful_timeout_seconds:
            return updates or None
        logger.warning(
            "[RUN_TIMEOUT] graceful deadline reached (%.1fs >= %.1fs) — requesting synthesis",
            elapsed,
            self.graceful_timeout_seconds,
        )
        updates["run_timeout_synthesis_requested"] = True
        updates["messages"] = [HumanMessage(content=_SYNTHESIS_PROMPT)]
        return updates

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        if not state.get("run_timeout_synthesis_requested"):
            return None
        return stop_updates(ABT_RUN_WARNING_TIMEOUT, reason=f"graceful deadline of {self.graceful_timeout_seconds}s")

    @hook_config(can_jump_to=["end"])
    @override
    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        started_at = state.get("run_timeout_started_at")
        if started_at is None:
            started_at = time.time()
            updates["run_timeout_started_at"] = started_at
        if state.get("run_timeout_synthesis_requested"):
            return updates or None
        elapsed = time.time() - started_at
        if elapsed < self.graceful_timeout_seconds:
            return updates or None
        logger.warning(
            "[RUN_TIMEOUT] graceful deadline reached (%.1fs >= %.1fs) — requesting synthesis",
            elapsed,
            self.graceful_timeout_seconds,
        )
        updates["run_timeout_synthesis_requested"] = True

        if self._synthesis_model_factory is not None and self._synthesis_settings is not None:
            text = await invoke_synthesis(
                model_factory=self._synthesis_model_factory,
                messages=state.get("messages") or [],
                settings=self._synthesis_settings,
                trigger_reason=SYNTHESIS_TRIGGER,
                output_schema=self._output_schema,
            )
            if text:
                return {
                    **updates,
                    **stop_updates(
                        ABT_RUN_WARNING_TIMEOUT,
                        text=text,
                        reason=f"graceful deadline of {self.graceful_timeout_seconds}s",
                    ),
                }
            logger.warning("[RUN_TIMEOUT] synthesis model returned empty — falling back to executor")

        updates["messages"] = [HumanMessage(content=_SYNTHESIS_PROMPT)]
        return updates

    @hook_config(can_jump_to=["end"])
    @override
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.after_model(state, runtime)


def resolve_run_timeout_settings(
    *,
    graceful_timeout_seconds: float | None,
    synthesis: SynthesisSettings | None = None,
) -> RunTimeoutSettings | None:
    if graceful_timeout_seconds is None:
        return None
    return RunTimeoutSettings(graceful_timeout_seconds=float(graceful_timeout_seconds), synthesis=synthesis)


def build_run_timeout_middleware(
    settings: RunTimeoutSettings,
    *,
    synthesis_model_factory: Callable[[], Any] | None = None,
    output_schema: type | None = None,
) -> list[RunTimeoutMiddleware]:
    return [
        RunTimeoutMiddleware(
            settings.graceful_timeout_seconds,
            synthesis_model_factory=synthesis_model_factory,
            synthesis_settings=settings.synthesis,
            output_schema=output_schema,
        )
    ]
