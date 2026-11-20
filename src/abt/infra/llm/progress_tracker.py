"""Adaptive progress tracking — terminates agents that aren't making progress.

Counts "useful" model iterations (those that produce tool calls or substantial
new text) vs total iterations.  When the progress rate drops below a threshold
after an initial warm-up period, the middleware injects a graceful wrap-up.

Lighter than :class:`~deepagents.middleware.rubric.RubricMiddleware` (no LLM
call needed); complements loop detection which catches *repetition* patterns,
while this catches *stagnation* patterns (agent produces varied but unhelpful
output without advancing toward the goal).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, NotRequired, override

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage

from abt.infra.llm.loop_detection.middleware import current_turn_messages, turn_start_id
from abt.infra.llm.run_stop import finalize_stopped_run, is_final_answer, stop_updates
from abt.log import get_logger

logger = get_logger(__name__)

ABT_RUN_WARNING_STAGNATION = "stagnation_detected"

_MIN_OUTPUT_CHARS = 80

_STATE_TURN_START_ID = "progress_tracker_turn_start_id"


class _ProgressTrackerState(AgentState):
    """Private per-run field merged into the compiled graph's state schema."""

    progress_tracker_turn_start_id: NotRequired[Annotated[str | None, PrivateStateAttr]]


@dataclass(frozen=True)
class ProgressTrackerSettings:
    """Resolved progress-tracker options."""

    enabled: bool = True
    warmup_calls: int = 10
    check_interval: int = 5
    min_progress_rate: float = 0.3

    def __post_init__(self) -> None:
        if self.check_interval < 1:
            raise ValueError("check_interval must be >= 1")
        if self.warmup_calls < 1:
            raise ValueError("warmup_calls must be >= 1")


class ProgressTrackerMiddleware(AgentMiddleware):
    """Terminates agents whose useful-iteration rate drops below threshold.

    Derives counts from the current turn's messages on each check (no counters of its own),
    so concurrent or resumed runs cannot corrupt shared state. A checkpointed thread carries
    every earlier turn: they must not count, or a long conversation reads as stagnation.
    """

    state_schema = _ProgressTrackerState

    def __init__(
        self,
        settings: ProgressTrackerSettings,
        *,
        synthesis_model_factory: Callable[[], Any] | None = None,
        synthesis_settings: Any | None = None,
        output_schema: type | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._output_schema = output_schema
        self._synthesis_model_factory = synthesis_model_factory
        self._synthesis_settings = synthesis_settings

    @override
    def before_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        # Runs once per fresh entry from START (not on a `Command(resume=...)`), when the newest
        # HumanMessage is this turn's input — the same boundary loop detection records.
        return {_STATE_TURN_START_ID: turn_start_id(state.get("messages") or [])}

    @override
    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    def _stagnation(self, state: Any) -> str | None:
        """The reason when the useful-iteration rate has dropped below the threshold, else ``None``."""
        if not self._settings.enabled:
            return None
        messages = current_turn_messages(state.get("messages") or [], state.get(_STATE_TURN_START_ID))
        ai_messages = [m for m in messages if isinstance(m, AIMessage)]
        total = len(ai_messages)

        if total < self._settings.warmup_calls:
            return None
        if total % self._settings.check_interval != 0:
            return None

        useful = sum(1 for m in ai_messages if self._is_useful(m))
        rate = useful / total
        if rate >= self._settings.min_progress_rate:
            return None

        logger.warning(
            "[PROGRESS] stagnation detected: useful=%d/%d (%.0f%%) — ending the run",
            useful,
            total,
            rate * 100,
        )
        return f"{useful} of {total} model turns made progress"

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        stalled = self._stagnation(state)
        if stalled is None:
            return None
        return stop_updates(ABT_RUN_WARNING_STAGNATION, detector="progress_tracker", reason=stalled)

    @hook_config(can_jump_to=["end"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        stalled = self._stagnation(state)
        if stalled is None:
            return None
        thread = state.get("messages") or []
        schema_name = self._output_schema.__name__ if self._output_schema else ""
        if is_final_answer(thread, schema_tool_name=schema_name) and self._is_useful(thread[-1]):
            # A substantive answer (including the ``output_schema`` tool call) already ends the run: record the stop,
            # but never synthesise over it. A short text-only turn is not an answer; it is the tracker's own sign of
            # no progress.
            return stop_updates(ABT_RUN_WARNING_STAGNATION, detector="progress_tracker", reason=stalled)
        return await finalize_stopped_run(
            kind=ABT_RUN_WARNING_STAGNATION,
            detector="progress_tracker",
            reason=stalled,
            # The whole thread, not just this turn: a follow-up question is often only answerable from earlier turns.
            messages=state.get("messages") or [],
            synthesis_model_factory=self._synthesis_model_factory,
            synthesis_settings=self._synthesis_settings,
            output_schema=self._output_schema,
        )

    @staticmethod
    def _is_useful(msg: Any) -> bool:
        if not isinstance(msg, AIMessage):
            return False
        if getattr(msg, "tool_calls", None):
            return True
        content = msg.content
        if isinstance(content, str):
            return len(content) > _MIN_OUTPUT_CHARS
        if isinstance(content, list):
            total = sum(len(block.get("text", "")) if isinstance(block, dict) else len(str(block)) for block in content)
            return total > _MIN_OUTPUT_CHARS
        return False
