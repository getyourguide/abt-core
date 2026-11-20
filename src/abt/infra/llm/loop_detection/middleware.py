"""LangChain middleware wrapper for loop detection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Annotated, Any, NotRequired, override

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import AgentState, PrivateStateAttr

from abt.infra.guardrail_telemetry import read_guardrails_summary
from abt.infra.llm.loop_detection.config import LoopDetectionSettings
from abt.infra.llm.loop_detection.detectors import DetectorEngine
from abt.infra.llm.loop_detection.message_parsing import total_message_chars
from abt.infra.llm.loop_detection_handlers import (
    DetectorHit,
    HandlerRuntime,
    after_synthesis_turn,
    handle_detector_hit_async,
    handle_detector_hit_sync,
)
from abt.log import get_logger

logger = get_logger(__name__)

# Keys under which HandlerRuntime's fields are threaded through graph *state* — see the
# module-level note on _LoopDetectionState for why this replaced a ContextVar.
_STATE_SYNTHESIS_REQUESTED = "loop_detection_synthesis_requested"
_STATE_SYNTHESIS_EXITS_RUN = "loop_detection_synthesis_exits_run"
_STATE_RUN_BLOCKED = "loop_detection_run_blocked"
_STATE_ROLLED_BACK = "loop_detection_rolled_back"
_STATE_STOP_DETECTOR = "loop_detection_stop_detector"
_STATE_STOP_REASON = "loop_detection_stop_reason"
_STATE_TURN_START_ID = "loop_detection_turn_start_id"


def turn_start_id(messages: list[Any]) -> str | None:
    """Id of the newest HumanMessage when the turn starts — the input of this turn."""
    for msg in reversed(messages):
        if getattr(msg, "type", "") == "human":
            return getattr(msg, "id", None)
    return None


def current_turn_messages(messages: list[Any], turn_start_id: str | None) -> list[Any]:
    """Messages from this turn's input onward; the whole list when the input is not found.

    A checkpointed thread carries every earlier turn: detectors must not count those, and
    ``rollback`` must never truncate past the turn's own input.
    """
    if not turn_start_id:
        return messages
    for i in range(len(messages) - 1, -1, -1):
        if getattr(messages[i], "id", None) == turn_start_id:
            return messages[i:]
    return messages


class _LoopDetectionState(AgentState):
    """Private per-run fields merged into the compiled graph's state schema.

    Per-run state lives in graph state, not in a ``ContextVar``: LangGraph runs each middleware
    hook invocation in its own copied ``contextvars.Context``, so a ``ContextVar.set()`` in
    ``before_model``/``abefore_model`` is not visible to ``after_model``/``aafter_model`` on the next
    step. Graph state is threaded through every step by LangGraph itself.
    """

    loop_detection_synthesis_requested: NotRequired[Annotated[bool, PrivateStateAttr]]
    loop_detection_synthesis_exits_run: NotRequired[Annotated[bool, PrivateStateAttr]]
    loop_detection_run_blocked: NotRequired[Annotated[bool, PrivateStateAttr]]
    loop_detection_rolled_back: NotRequired[Annotated[list[str], PrivateStateAttr]]
    loop_detection_stop_detector: NotRequired[Annotated[str, PrivateStateAttr]]
    loop_detection_stop_reason: NotRequired[Annotated[str, PrivateStateAttr]]
    loop_detection_turn_start_id: NotRequired[Annotated[str | None, PrivateStateAttr]]


class LoopDetectionMiddleware(AgentMiddleware):
    """Detects and breaks stuck tool-call loops before they exhaust the token budget.

    Detector counts are derived from ``state["messages"]`` on each invocation.
    ``on_critical: synthesize``/``reflect``/``rollback`` additionally thread a handful of
    per-run coordination flags through graph state (see :class:`_LoopDetectionState`).

    Enabled via ``abt.yaml``::

        loop_detection:
          enabled: true
          warn_threshold: 5
          critical_threshold: 10

    Or per-agent frontmatter override::

        loop_detection:
          critical_threshold: 8
    """

    state_schema = _LoopDetectionState

    def __init__(
        self,
        settings: LoopDetectionSettings,
        *,
        reflection_model: Any | None = None,
        reflection_model_factory: Callable[[], Any] | None = None,
        synthesis_model_factory: Callable[[], Any] | None = None,
        synthesis_settings: Any | None = None,
        output_schema_tool_name: str | None = None,
        output_schema: type | None = None,
    ) -> None:
        super().__init__()
        if settings.warn_threshold >= settings.critical_threshold:
            logger.warning(
                "[LOOP_DETECT] warn_threshold (%d) >= critical_threshold (%d); adjusting critical to warn+1",
                settings.warn_threshold,
                settings.critical_threshold,
            )
            settings = replace(settings, critical_threshold=settings.warn_threshold + 1)
        self.settings = settings
        self._detectors = DetectorEngine(settings=settings)
        self._reflection_model = reflection_model
        self._reflection_model_factory = reflection_model_factory
        self._synthesis_model_factory = synthesis_model_factory
        self._synthesis_settings = synthesis_settings
        self._reflection_model_resolved: Any | None = None
        self._output_schema_tool_name = output_schema_tool_name or ""
        self._output_schema = output_schema
        self._reflection_init_failed = False

    @staticmethod
    def _runtime_from_state(state: Any) -> HandlerRuntime:
        return HandlerRuntime(
            synthesis_requested=bool(state.get(_STATE_SYNTHESIS_REQUESTED, False)),
            synthesis_exits_run=bool(state.get(_STATE_SYNTHESIS_EXITS_RUN, True)),
            run_blocked=bool(state.get(_STATE_RUN_BLOCKED, False)),
            rolled_back=list(state.get(_STATE_ROLLED_BACK) or []),
            stop_detector=str(state.get(_STATE_STOP_DETECTOR) or ""),
            stop_reason=str(state.get(_STATE_STOP_REASON) or ""),
        )

    @staticmethod
    def _runtime_updates(rt: HandlerRuntime) -> dict[str, Any]:
        return {
            _STATE_SYNTHESIS_REQUESTED: rt.synthesis_requested,
            _STATE_SYNTHESIS_EXITS_RUN: rt.synthesis_exits_run,
            _STATE_RUN_BLOCKED: rt.run_blocked,
            _STATE_ROLLED_BACK: rt.rolled_back,
            _STATE_STOP_DETECTOR: rt.stop_detector,
            _STATE_STOP_REASON: rt.stop_reason,
        }

    @override
    def before_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        # Every abt run gets a real checkpointer by default (memory/sqlite/bedrock_agentcore
        # — see create_agent_from_config), so graph state, unlike the ContextVar it replaced,
        # CAN survive past this run: a long-lived thread's prior checkpoint may still carry
        # `run_blocked`/`synthesis_requested` from an earlier, already-completed turn, which
        # would silently disable detection (or force a bogus empty answer) on a brand new,
        # unrelated turn. `before_agent` runs once on every fresh entry from START (a genuine
        # resume via `Command(resume=...)` skips it — no reset needed there, since it's the
        # same run continuing), so resetting here reproduces the correct half of the
        # ContextVar design without reintroducing the bug it also had.
        # It is also the one point where the turn's input is the newest HumanMessage, so it
        # is where the turn boundary is recorded (see current_turn_messages).
        return {
            _STATE_SYNTHESIS_REQUESTED: False,
            _STATE_SYNTHESIS_EXITS_RUN: True,
            _STATE_RUN_BLOCKED: False,
            _STATE_ROLLED_BACK: [],
            _STATE_STOP_DETECTOR: "",
            _STATE_STOP_REASON: "",
            _STATE_TURN_START_ID: turn_start_id(state.get("messages") or []),
        }

    @override
    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    def _resolve_reflection_model(self) -> Any | None:
        if self._reflection_init_failed:
            return None
        if self._reflection_model_resolved is not None:
            return self._reflection_model_resolved
        if self._reflection_model is not None:
            self._reflection_model_resolved = self._reflection_model
            return self._reflection_model_resolved
        if self._reflection_model_factory is None:
            return None
        try:
            self._reflection_model_resolved = self._reflection_model_factory()
        except Exception:
            self._reflection_init_failed = True
            logger.exception("[LOOP_DETECT] failed to initialize reflection model")
            return None
        return self._reflection_model_resolved

    def _hit_for_state(self, state: Any, rt: HandlerRuntime) -> tuple[list[Any], DetectorHit] | None:
        if rt.synthesis_requested or rt.run_blocked:
            return None
        messages = current_turn_messages(state.get("messages") or [], state.get(_STATE_TURN_START_ID))
        if self.settings.thread_chars_threshold is not None:
            # Invalidate so _update_thread_chars_peak recomputes for this message list;
            # the cached value is reused by DetectorEngine._check_thread_chars below.
            self._detectors.cached_thread_chars = -1
            self._update_thread_chars_peak(messages)
        hit = self._detectors.pick_hit(messages)
        if hit is None:
            return None
        return messages, hit

    def _update_thread_chars_peak(self, messages: list[Any]) -> None:
        chars = self._detectors.cached_thread_chars
        if chars < 0:
            chars = total_message_chars(messages)
            self._detectors.cached_thread_chars = chars
        summary = read_guardrails_summary()
        if summary is None:
            return
        summary.thread_chars_peak = max(summary.thread_chars_peak, chars)

    def _record_loop_event(self, hit: DetectorHit) -> None:
        summary = read_guardrails_summary()
        if summary is None:
            return
        summary.record_loop_event(detector=hit.detector, level=hit.level, tool=hit.tool)
        logger.info(
            "[LOOP_DETECT] %s %s → %s tool=%r",
            hit.detector,
            hit.level.upper(),
            hit.mode,
            hit.tool or "",
        )

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        rt = self._runtime_from_state(state)
        prepared = self._hit_for_state(state, rt)
        if prepared is None:
            return None
        messages, hit = prepared
        result = handle_detector_hit_sync(
            hit,
            messages,
            runtime=rt,
            reflection_model=None,
            reflection_settings=self.settings.reflection,
        )
        if result is None:
            return None
        self._record_loop_event(hit)
        return {**result, **self._runtime_updates(rt)}

    @hook_config(can_jump_to=["end"])
    @override
    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        rt = self._runtime_from_state(state)
        prepared = self._hit_for_state(state, rt)
        if prepared is None:
            return None
        messages, hit = prepared
        reflection_model = self._resolve_reflection_model() if hit.mode == "reflect" else None
        result = await handle_detector_hit_async(
            hit,
            messages,
            runtime=rt,
            reflection_model=reflection_model,
            reflection_settings=self.settings.reflection,
            synthesis_model_factory=self._synthesis_model_factory,
            synthesis_settings=self._synthesis_settings,
            output_schema_tool_name=self._output_schema_tool_name or None,
            output_schema=self._output_schema,
            thread_messages=state.get("messages") or [],
        )
        if result is None:
            return None
        self._record_loop_event(hit)
        return {**result, **self._runtime_updates(rt)}

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        rt = self._runtime_from_state(state)
        was_requested = rt.synthesis_requested
        result = after_synthesis_turn(rt)
        if not was_requested:
            # after_synthesis_turn no-oped (nothing was pending) — nothing changed, so
            # don't churn state with an identical rewrite of it on every single turn.
            return None
        return {**(result or {}), **self._runtime_updates(rt)}

    @hook_config(can_jump_to=["end"])
    @override
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.after_model(state, runtime)


def build_loop_detection_middleware(
    settings: LoopDetectionSettings,
    *,
    reflection_model: Any | None = None,
    reflection_model_factory: Callable[[], Any] | None = None,
    synthesis_model_factory: Callable[[], Any] | None = None,
    synthesis_settings: Any | None = None,
    output_schema_tool_name: str | None = None,
    output_schema: type | None = None,
) -> list[LoopDetectionMiddleware]:
    """Return a list containing one :class:`LoopDetectionMiddleware` instance."""
    return [
        LoopDetectionMiddleware(
            settings,
            reflection_model=reflection_model,
            reflection_model_factory=reflection_model_factory,
            synthesis_model_factory=synthesis_model_factory,
            synthesis_settings=synthesis_settings,
            output_schema_tool_name=output_schema_tool_name,
            output_schema=output_schema,
        )
    ]
