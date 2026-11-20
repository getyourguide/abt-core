"""Token-budget enforcement middleware for the abt agent loop.

Tracks cumulative input+output tokens across one turn's agentic loop (a whole checkpointed
conversation with ``scope="thread"``) using ``AbtAgentState._abt_total_tokens`` (sum-reducer)
for O(1) budget checks.
When the running total exceeds ``max_total_tokens``, the middleware injects an
AIMessage with a known marker key (``abt_run_warning: "budget_exhausted"``) and
jumps to the graph end node.

When a ``synthesis_model`` is configured, the synthesis is produced by calling
:func:`~abt.infra.llm.synthesis.invoke_synthesis` instead of emitting a canned
AIMessage.

Uses :class:`langchain.agents.middleware.AgentMiddleware`'s ``after_model`` hook
so enforcement lives inside the supported middleware lifecycle — unlike the old
``TokenAuditCallback`` approach which raised inside a LangChain callback and was
silently swallowed.

Each agent receives its own middleware instance (created in
``create_agent_from_config``), so the instance-level high-water mark is safe
for concurrent sub-agents.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, NotRequired, override

from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware, hook_config
from langchain.agents.middleware.model_call_limit import ModelCallLimitState
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.channels.untracked_value import UntrackedValue

try:
    from langgraph.config import get_config as _lg_get_config
except ImportError:  # pragma: no cover
    _lg_get_config = None  # type: ignore[assignment]

from abt.infra.guardrail_telemetry import read_guardrails_summary
from abt.infra.llm.constants import (
    ABT_RUN_WARNING_BUDGET,
)
from abt.infra.llm.loop_detection.middleware import turn_start_id
from abt.infra.llm.run_stop import (
    finalize_stopped_run,
    is_final_answer,
    stop_from_message,
    stop_message,
    stop_updates,
)
from abt.log import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class TokenBudgetSettings:
    """Resolved token-budget enforcement options (attached to :class:`~abt.runtime.AgentConfig`)."""

    max_total_tokens: int


class _GraceTurnState(ModelCallLimitState):
    """Private per-run field merged into the compiled graph's state schema.

    ``_abt_grace_used`` lives in graph state, not in a ``ContextVar``-backed instance attribute: LangGraph's
    Pregel executor runs each middleware hook invocation in its own copied ``contextvars.Context``, so a
    ``ContextVar.set()`` in one ``before_model``/``abefore_model`` call is invisible on the next call
    within the same run. Graph state is threaded through every step by LangGraph itself. Annotated with
    ``UntrackedValue``, the same channel type this state schema's own ``run_model_call_count`` field uses:
    never checkpointed, so it naturally resets to unset on every fresh run — no explicit
    ``before_agent`` reset hook needed, unlike the plain-``PrivateStateAttr`` fields on
    ``RunTimeoutMiddleware``/``LoopDetectionMiddleware`` (which *are* checkpointed and would
    otherwise leak a stale flag from an earlier completed run on the same thread).
    """

    _abt_grace_used: NotRequired[Annotated[bool, UntrackedValue, PrivateStateAttr]]


class AbtModelCallLimitMiddleware(ModelCallLimitMiddleware):
    """``ModelCallLimitMiddleware`` that tags limit-exit messages for :mod:`abt.infra.stream_adapter`.

    LangChain's stock middleware injects a plain AIMessage without
    ``abt_run_warning``; without this subclass ``run_warning`` would stay empty and
    output-schema soft-skip would not apply.

    When ``grace_turn=True``, hitting the limit doesn't immediately jump to end: the
    *first* time, it injects a "wrap up now" nudge and lets the model take one real
    turn (mirroring :mod:`abt.infra.llm.loop_detection_handlers`'s critical-reflect
    two-phase dance), so a subagent has a chance to emit a real structured response
    instead of the graph ending with a canned message and ``output: null``. Only if
    the limit is still hit *after* that grace turn does it fall back to the normal
    ``exit_behavior="end"`` path. Defaults to ``False`` — existing agents that never
    opt in keep today's immediate-exit behavior.
    """

    state_schema = _GraceTurnState

    def __init__(
        self,
        *,
        thread_limit: int | None = None,
        run_limit: int | None = None,
        exit_behavior: str = "end",
        grace_turn: bool = False,
        output_schema_tool_name: str | None = None,
        synthesis_model_factory: Callable[[], Any] | None = None,
        synthesis_settings: Any | None = None,
        output_schema: type | None = None,
    ) -> None:
        super().__init__(thread_limit=thread_limit, run_limit=run_limit, exit_behavior=exit_behavior)
        self._grace_turn_enabled = grace_turn
        self._output_schema_tool_name = output_schema_tool_name or ""
        self._synthesis_model_factory = synthesis_model_factory
        self._synthesis_settings = synthesis_settings
        self._output_schema = output_schema

    def _limit_reached(self, state: Any) -> bool:
        thread_count = state.get("thread_model_call_count", 0)
        run_count = state.get("run_model_call_count", 0)
        return (self.thread_limit is not None and thread_count >= self.thread_limit) or (
            self.run_limit is not None and run_count >= self.run_limit
        )

    def _grace_nudge(self) -> dict[str, Any]:
        marker = "[model_call_limit]"
        if self._output_schema_tool_name:
            body = (
                f"{marker} Call budget reached. Use the evidence gathered so far — wrap up now and "
                f"return your final `{self._output_schema_tool_name}` JSON. Do not call any more tools."
            )
        else:
            body = (
                f"{marker} Call budget reached. Use the evidence gathered so far — wrap up now with "
                "your final answer. Do not call any more tools."
            )
        return {"messages": [HumanMessage(content=body)], "_abt_model_calls": 1, "_abt_grace_used": True}

    def _tag_limit_exit(self, result: dict[str, Any] | None) -> dict[str, Any] | None:
        """Replace LangChain's canned limit sentence with the typed stop; its text moves to ``reason``.

        Idempotent: LangChain's async hook calls ``self.before_model``, so a result can arrive already tagged.
        """
        if not result or "messages" not in result:
            return result
        closing = [
            stop_message(ABT_RUN_WARNING_BUDGET, detector="model_call_limit", reason=str(msg.content))
            if isinstance(msg, AIMessage) and stop_from_message(msg) is None
            else msg
            for msg in result["messages"]
        ]
        return result | {"messages": closing}

    @hook_config(can_jump_to=["end"])
    @override
    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        summary = read_guardrails_summary()
        if summary is not None:
            summary.model_calls += 1
        if self._grace_turn_enabled and not state.get("_abt_grace_used", False) and self._limit_reached(state):
            return self._grace_nudge()
        tagged = self._tag_limit_exit(super().before_model(state, runtime))
        if tagged is not None and "_abt_model_calls" not in tagged:
            tagged["_abt_model_calls"] = 1
        elif tagged is None:
            return {"_abt_model_calls": 1}
        return tagged

    @hook_config(can_jump_to=["end"])
    @override
    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        summary = read_guardrails_summary()
        if summary is not None:
            summary.model_calls += 1
        if self._grace_turn_enabled and not state.get("_abt_grace_used", False) and self._limit_reached(state):
            return self._grace_nudge()
        tagged = self._tag_limit_exit(await super().abefore_model(state, runtime))
        if tagged is not None and tagged.get("jump_to") == "end":
            # The limit ended the run: let the synthesis model write the answer from the thread, as the
            # other guards do. Without one the stop carries no answer.
            stop = stop_from_message(tagged["messages"][-1])
            if stop is not None:
                return await finalize_stopped_run(
                    kind=stop.kind,
                    detector=stop.detector,
                    reason=stop.reason,
                    messages=state.get("messages") or [],
                    synthesis_model_factory=self._synthesis_model_factory,
                    synthesis_settings=self._synthesis_settings,
                    output_schema=self._output_schema,
                    extra={"_abt_model_calls": 1},
                )
        if tagged is not None and "_abt_model_calls" not in tagged:
            tagged["_abt_model_calls"] = 1
        elif tagged is None:
            return {"_abt_model_calls": 1}
        return tagged


_STATE_TURN_ID = "token_budget_turn_id"


class _TokenBudgetState(AgentState):
    """Private per-run field merged into the compiled graph's state schema."""

    token_budget_turn_id: NotRequired[Annotated[str | None, PrivateStateAttr]]


class TokenBudgetMiddleware(AgentMiddleware):
    """Enforces a cumulative input+output token cap across the full agentic loop.

    Uses ``AbtAgentState._abt_total_tokens`` (sum-reducer) for O(1) budget checks.
    Each ``after_model`` call extracts the last message's token delta and adds it to
    the accumulated state total.  When the running total exceeds ``max_total_tokens``,
    the middleware jumps to ``end`` with a graceful wrap-up message.

    ``scope="run"`` (default) zeroes the accumulated total whenever a turn starts, so a
    long-lived checkpointed thread (a Slack conversation, ``--thread-id``) gets the full
    budget on every turn. ``scope="thread"`` keeps the total across turns — a cap on the
    whole conversation.

    Complements :class:`langchain.agents.middleware.ModelCallLimitMiddleware` (which
    caps model *call count*) with a *token volume* cap.  Both use ``exit_behavior='end'``
    so the model can write a partial-results summary before the graph terminates.

    Configuration example in ``abt.yaml``::

        config:
          max_total_tokens: 400000

    Or per-agent frontmatter::

        max_total_tokens: 700000
    """

    state_schema = _TokenBudgetState

    def __init__(
        self,
        max_total_tokens: int,
        *,
        synthesis_model_factory: Callable[[], Any] | None = None,
        synthesis_settings: Any | None = None,
        output_schema: type | None = None,
        scope: Literal["run", "thread"] = "run",
        include_subagent_credits: bool = True,
    ) -> None:
        super().__init__()
        if max_total_tokens < 1:
            raise ValueError(f"max_total_tokens must be ≥ 1, got {max_total_tokens}")
        self.max_total_tokens = max_total_tokens
        self.scope = scope
        # A subagent inherits its parent's run config, credits included; the cap it enforces is its own.
        self._include_subagent_credits = include_subagent_credits
        self._synthesis_model_factory = synthesis_model_factory
        self._synthesis_settings = synthesis_settings
        self._output_schema = output_schema

    def _extract_last_delta(self, messages: list[Any]) -> int:
        """Extract token usage from the most recent AI message only (O(1))."""
        for msg in reversed(messages):
            usage = getattr(msg, "usage_metadata", None)
            if usage:
                try:
                    return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
                except (TypeError, ValueError):
                    pass
                break
        return 0

    @override
    def before_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        # `_abt_total_tokens` is checkpointed (a sum-reducer channel), so a thread's earlier turns
        # would otherwise count against this one. `before_agent` runs once per fresh entry from START,
        # not on a `Command(resume=...)`, so a run resumed after an approval keeps its total. A stream
        # retry (`run_agent_stream`) also re-enters from START, but with the same input message: the
        # turn id tells it apart from a new turn, so a transient failure cannot refund spent tokens.
        # The reducer only adds, hence the negative delta.
        if self.scope == "thread":
            return None
        turn_id = turn_start_id(state.get("messages") or [])
        if turn_id is not None and turn_id == state.get(_STATE_TURN_ID):
            return None
        update: dict[str, Any] = {_STATE_TURN_ID: turn_id}
        carried = int(state.get("_abt_total_tokens", 0))
        if carried:
            update["_abt_total_tokens"] = -carried
        return update

    @override
    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Accumulate tokens and enforce budget using state-native tracking.

        Reads ``_abt_total_tokens`` from graph state (O(1) via sum-reducer),
        adds the last message's delta and any subagent credits, then checks
        against ``max_total_tokens``.  Emits an incremental delta update so
        the graph's reducer maintains the running total.
        """
        messages = state.get("messages") or []
        state_tokens = state.get("_abt_total_tokens", 0)
        delta = self._extract_last_delta(messages)
        total_used = state_tokens + delta + (_read_subagent_credits() if self._include_subagent_credits else 0)

        if total_used >= self.max_total_tokens:
            logger.warning(
                "[TOKEN_BUDGET] cap reached: %d >= %d tokens — injecting graceful wrap-up",
                total_used,
                self.max_total_tokens,
            )
            return self._budget_exhausted_exit(delta, total_used)

        logger.debug("[TOKEN_BUDGET] %d / %d tokens used", total_used, self.max_total_tokens)
        if delta > 0:
            return {"_abt_total_tokens": delta}
        return None

    def _finished(self, messages: list[Any]) -> bool:
        """The turn that crossed the cap was already the answer: the run ends by itself, so nothing to stop."""
        return is_final_answer(messages, schema_tool_name=self._output_schema.__name__ if self._output_schema else "")

    def _budget_exhausted_exit(self, delta: int = 0, total_used: int = 0, *, text: str = "") -> dict[str, Any]:
        return stop_updates(
            ABT_RUN_WARNING_BUDGET,
            text=text,
            reason=f"{total_used} of {self.max_total_tokens} tokens used",
            extra={"_abt_total_tokens": delta},
        )

    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        state_tokens = state.get("_abt_total_tokens", 0)
        delta = self._extract_last_delta(messages)
        total_used = state_tokens + delta + (_read_subagent_credits() if self._include_subagent_credits else 0)

        if total_used >= self.max_total_tokens:
            if self._finished(messages):
                # The turn that crossed the cap is already the answer. Record the stop, but a synthesis call
                # would only add a second answer to it.
                logger.warning(
                    "[TOKEN_BUDGET] cap reached by the final answer: %d >= %d", total_used, self.max_total_tokens
                )
                return self._budget_exhausted_exit(delta, total_used)
            logger.warning(
                "[TOKEN_BUDGET] cap reached: %d >= %d tokens — invoking synthesis",
                total_used,
                self.max_total_tokens,
            )
            return await finalize_stopped_run(
                kind=ABT_RUN_WARNING_BUDGET,
                reason=f"{total_used} of {self.max_total_tokens} tokens used",
                messages=messages,
                synthesis_model_factory=self._synthesis_model_factory,
                synthesis_settings=self._synthesis_settings,
                output_schema=self._output_schema,
                extra={"_abt_total_tokens": delta},
            )

        logger.debug("[TOKEN_BUDGET] %d / %d tokens used", total_used, self.max_total_tokens)
        if delta > 0:
            return {"_abt_total_tokens": delta}
        return None


def _read_subagent_credits() -> int:
    """Read accumulated subagent token credits from the active LangGraph run config.

    Returns ``0`` when not inside a LangGraph execution or when the credits key is
    absent (e.g. for agents that don't use subagents).
    """
    if _lg_get_config is None:
        return 0
    try:
        cfg = _lg_get_config()
        configurable = cfg.get("configurable") or {}
        if not configurable.get("_abt_subagent_credits_owner", False):
            return 0
        credits = configurable.get("_abt_subagent_credits")
        if not credits:
            return 0
        return int(credits.get("total", 0))
    except Exception as exc:
        logger.debug("[TOKEN_BUDGET] could not read subagent credits from config: %s", exc)
        return 0
