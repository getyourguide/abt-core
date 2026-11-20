"""Per-tool call-count limit — caps how many times one tool may run in a single run.

Complements :class:`~abt.infra.llm.token_budget_middleware.AbtModelCallLimitMiddleware`'s
global model-call cap: some tools (a search tool, a slow report generator, ...) are
individually expensive and can be called far more than useful before the global budget
trips. This caps them per-tool name instead of ending the whole run — once a tool hits
its limit, further calls short-circuit with an error `ToolMessage` instead of executing.

Deliberately a custom `wrap_tool_call` middleware rather than LangChain's own
``langchain.agents.middleware.ToolCallLimitMiddleware``: that one hooks `after_model`,
and every `before_model`/`after_model` middleware hook compiles to its own separate
LangGraph node (see `agent_factory.py`'s `recursion_limit` sizing). One native instance
covers a single tool name, so limiting N tools would add N extra recursion-consuming
node pairs. `wrap_tool_call` handlers are chained into the existing `"tools"` node
instead, so limiting any number of tools here costs zero extra graph nodes. The one hook
added, `before_agent`, runs once per turn and so is not part of a round-trip's cost.

A configured limit of `0` (or negative) is filtered out at construction — treated as
"no limit" for that tool, not "block immediately".

What counts: a call that *reached the tool*, whether it returned or raised. A call that was
blocked by the limit, served from the result cache, cancelled, or interrupted (it re-runs after
the resume) did not use a slot. A retry of a call whose previous attempt raised
(``tool_retry`` re-invokes the handler with the same call id) shares the slot of that call, so
the limit counts what the model asked for and does not depend on where ``tool_retry`` sits.

Two counts back the limit, because two things can go wrong:

* A call claims its slot *before* the tool runs: `ToolNode` executes the calls of one model
  step concurrently, so counting only after completion would let every parallel call see an
  empty count. That claim lives in memory, under a lock, keyed by the turn: one instance serves
  every concurrent invocation of its graph (parallel ``task`` calls to one subagent), and each
  starts from zero without touching another's slots.
* What already ran this turn is read back from the turn's own messages (a tool call the model
  made that has a result), like :mod:`~abt.infra.llm.progress_tracker` does. A run resumed after
  an approval — a new process, with a freshly built middleware — therefore carries on from where
  the paused one stopped, with nothing extra to checkpoint and nothing for an exception to lose.
  A new turn on the thread starts at zero.

The number of slots taken is the larger of the two: they overlap (a finished call is in both).
If the turn's own input message is no longer in the history (compaction dropped it) or has no id
(the graph assigns one to a message object, not to a ``("user", ...)`` tuple), nothing is read back
and only the in-memory count applies — the limit then fails open rather than blocking work that
should run.
"""

from __future__ import annotations

import threading
import uuid
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, NotRequired, override

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.errors import GraphBubbleUp

from abt.infra.llm.loop_detection.middleware import turn_start_id
from abt.infra.llm.tool_result_cache import CACHE_HIT_MARKER
from abt.log import get_logger

logger = get_logger(__name__)

_STATE_TURN_ID = "tool_call_limit_turn_id"

#: ``additional_kwargs`` flag on the message a blocked call gets, so it is not read back as a use.
_BLOCKED_KEY = "abt_tool_call_limit_blocked"


#: Turns whose in-memory slots are kept, least recently used dropped first. A turn with a call still running is
#: never dropped, so a second call of that turn cannot start from an empty count; any other dropped turn falls
#: back to what its own messages show (see the module docstring).
_MAX_TRACKED_TURNS = 1024


@dataclass
class _Slots:
    """One turn's in-memory claims."""

    counts: Counter[str] = field(default_factory=Counter)
    #: Calls that claimed a slot and have not finished: their turn is exempt from eviction because the claim has
    #: no result in the messages to be read back from yet.
    in_flight: int = 0
    #: Call ids whose last attempt raised: a re-invocation with the same id is a retry of a call
    #: that already holds its slot. Keyed on a *raised* attempt so that two distinct calls that
    #: happen to share an id (after a call that returned) both count.
    raised: set[str] = field(default_factory=set)


class _ToolCallLimitState(AgentState):
    """Private per-run field merged into the compiled graph's state schema."""

    tool_call_limit_turn_id: NotRequired[Annotated[str | None, PrivateStateAttr]]


def _is_cache_hit(result: Any) -> bool:
    """Whether *result* (a `wrap_tool_call` handler's return value) was served from cache."""
    content = getattr(result, "content", None)
    return isinstance(content, str) and content.startswith(CACHE_HIT_MARKER)


def _is_blocked(message: Any) -> bool:
    kwargs = getattr(message, "additional_kwargs", None)
    return isinstance(kwargs, Mapping) and bool(kwargs.get(_BLOCKED_KEY))


def _state_of(request: Any) -> Mapping[str, Any]:
    state = getattr(request, "state", None)
    return state if isinstance(state, Mapping) else {}


def _turn_messages(state: Mapping[str, Any]) -> list[Any]:
    """The current turn's messages — empty when the turn's input is not in the history any more."""
    turn_id = state.get(_STATE_TURN_ID)
    messages = state.get("messages") or []
    if not turn_id:
        return []
    for i in range(len(messages) - 1, -1, -1):
        if getattr(messages[i], "id", None) == turn_id:
            return list(messages[i:])
    return []


def _used_this_turn(state: Mapping[str, Any], tool_name: str) -> int:
    """How many calls to *tool_name* in this turn's messages reached the tool and got a result.

    A result belongs to the calls of the model message just before it, so call ids only have to
    be unique within one step: some providers restart them at ``0`` on every response, and
    matching on the id alone would then count a still-pending call as answered.
    """
    used = 0
    awaiting: dict[str, str] = {}
    for message in _turn_messages(state):
        if isinstance(message, AIMessage):
            awaiting = {call["id"]: call["name"] for call in message.tool_calls}
        elif isinstance(message, ToolMessage) and not _is_cache_hit(message) and not _is_blocked(message):
            used += awaiting.pop(message.tool_call_id, None) == tool_name
    return used


class ToolCallLimitMiddleware(AgentMiddleware):
    """Short-circuits a tool once it has been called *limits[tool_name]* times this turn.

    Calls served from the result cache (:mod:`abt.infra.llm.tool_result_cache`) cost nothing and
    don't count; a call that raises does.
    """

    state_schema = _ToolCallLimitState

    def __init__(self, limits: dict[str, int]) -> None:
        super().__init__()
        self._limits = {name: n for name, n in limits.items() if n > 0}
        self._slots: OrderedDict[str | None, _Slots] = OrderedDict()
        # Sync tools run on a thread pool; asyncio tasks can't interleave inside the critical
        # section (no await in it), so one lock covers both paths.
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return "ToolCallLimitMiddleware"

    @property
    def limited_tool_names(self) -> frozenset[str]:
        """The tool names this instance enforces a limit on (the names the model must emit)."""
        return frozenset(self._limits)

    @override
    def before_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        # Runs once per fresh entry from START, not on a `Command(resume=...)`, so a run resumed
        # after an approval keeps counting. A stream retry re-enters from START with the same input
        # message: the turn id tells it apart from a new turn, so a retry can't refund calls.
        turn_id = turn_start_id(state.get("messages") or [])
        if turn_id is not None and turn_id == state.get(_STATE_TURN_ID):
            return None
        # Input without an id gets a key of its own: invocations sharing one would wipe each other's claims.
        key = turn_id or uuid.uuid4().hex
        self._slots_for(key, fresh=True)
        return {_STATE_TURN_ID: key}

    def _slots_for(self, turn_id: str | None, *, fresh: bool = False) -> _Slots:
        with self._lock:
            slots = self._slots.get(turn_id)
            if slots is None or fresh:
                slots = self._slots[turn_id] = _Slots()
            self._slots.move_to_end(turn_id)
            for key in list(self._slots):
                if len(self._slots) <= _MAX_TRACKED_TURNS or key == turn_id:
                    break
                if self._slots[key].in_flight == 0:
                    del self._slots[key]
            return slots

    @override
    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    def _admit(
        self, slots: _Slots, tool_name: str, call_id: str | None, state: Mapping[str, Any]
    ) -> tuple[int | None, bool]:
        """Reserve a slot for the call. Returns ``(limit_if_full, claimed_a_new_slot)``."""
        limit = self._limits.get(tool_name)
        if limit is None:
            return None, False
        used_in_state = _used_this_turn(state, tool_name)
        with self._lock:
            if call_id in slots.raised:
                slots.raised.discard(call_id)
                return None, False
            taken = max(slots.counts[tool_name], used_in_state)
            if taken >= limit:
                return limit, False
            slots.counts[tool_name] = taken + 1
            slots.in_flight += 1
        return None, True

    def _finish(self, slots: _Slots, claimed: bool) -> None:
        if claimed:
            with self._lock:
                slots.in_flight -= 1

    def _give_back(self, slots: _Slots, tool_name: str, claimed: bool) -> None:
        if claimed:
            with self._lock:
                slots.counts[tool_name] -= 1

    def _on_exception(
        self, slots: _Slots, tool_name: str, call_id: str | None, claimed: bool, exc: BaseException
    ) -> None:
        if isinstance(exc, Exception) and not isinstance(exc, GraphBubbleUp):
            # The call ran and failed: it keeps its slot, and a retry of it shares that slot.
            if tool_name in self._limits and call_id is not None:
                with self._lock:
                    slots.raised.add(call_id)
            return
        # An interrupt re-runs after the resume (and counts then); a cancellation never finished.
        self._give_back(slots, tool_name, claimed)

    def _on_result(self, slots: _Slots, tool_name: str, claimed: bool, result: Any) -> None:
        if _is_cache_hit(result):
            self._give_back(slots, tool_name, claimed)

    def _limit_message(self, tool_name: str, limit: int, call_id: str) -> ToolMessage:
        logger.warning("[TOOL_CALL_LIMIT] %r exceeded limit of %d calls this run", tool_name, limit)
        return ToolMessage(
            content=(
                f"'{tool_name}' has reached its per-run limit of {limit} calls. "
                f"Do not call it again — work with what you already have, or try a different approach."
            ),
            tool_call_id=call_id,
            name=tool_name,
            status="error",
            additional_kwargs={_BLOCKED_KEY: True},
        )

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        tool_name = request.tool_call.get("name")
        call_id = request.tool_call.get("id")
        state = _state_of(request)
        slots = self._slots_for(state.get(_STATE_TURN_ID))
        limit, claimed = self._admit(slots, tool_name, call_id, state)
        if limit is not None:
            return self._limit_message(tool_name, limit, request.tool_call["id"])
        try:
            result = handler(request)
        except BaseException as exc:
            self._on_exception(slots, tool_name, call_id, claimed, exc)
            raise
        finally:
            self._finish(slots, claimed)
        self._on_result(slots, tool_name, claimed, result)
        return result

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        tool_name = request.tool_call.get("name")
        call_id = request.tool_call.get("id")
        state = _state_of(request)
        slots = self._slots_for(state.get(_STATE_TURN_ID))
        limit, claimed = self._admit(slots, tool_name, call_id, state)
        if limit is not None:
            return self._limit_message(tool_name, limit, request.tool_call["id"])
        try:
            result = await handler(request)
        except BaseException as exc:
            self._on_exception(slots, tool_name, call_id, claimed, exc)
            raise
        finally:
            self._finish(slots, claimed)
        self._on_result(slots, tool_name, claimed, result)
        return result
