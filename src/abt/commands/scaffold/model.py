"""The model call: a bounded read-only exploration loop, then one structured plan call."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar, cast

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from abt.infra.llm.tool_message_repair import repair_tool_messages
from abt.log import get_logger

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import BaseMessage

logger = get_logger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)
_T = TypeVar("_T")


#: Bound on tool-calling rounds in :func:`agenerate_plan`'s exploration loop before the
#: model must produce its final structured plan — same role as ``MAX_CLARIFYING_ROUNDS``:
#: stops a model that keeps reading instead of answering.
MAX_EXPLORATION_ROUNDS = 6


@dataclass(slots=True)
class ModelUsage:
    """Model calls and tokens spent by one create/modify call, summed over every attempt."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, message: object) -> None:
        self.calls += 1
        meta = getattr(message, "usage_metadata", None) or {}
        self.input_tokens += int(meta.get("input_tokens") or 0)
        self.output_tokens += int(meta.get("output_tokens") or 0)


class ModelClock:
    """Model time left for one attempt.

    Only awaited model calls draw it down, so a person taking time to answer a clarifying question never
    uses up ``--timeout``.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._left = seconds

    async def run(self, call: Callable[[], Awaitable[_T]]) -> _T:
        if self._left <= 0:
            raise TimeoutError("the model time for this attempt ran out")
        started = time.monotonic()
        try:
            return await asyncio.wait_for(call(), timeout=self._left)
        finally:
            self._left -= time.monotonic() - started


async def _run_exploration_loop(
    model: BaseChatModel,
    messages: list[BaseMessage],
    tools: list[BaseTool],
    *,
    max_rounds: int,
    clock: ModelClock,
    usage: ModelUsage,
) -> list[BaseMessage]:
    """Let *model* call *tools* read-only for up to *max_rounds*, appending each round's
    ``AIMessage``/``ToolMessage``s to a copy of *messages*. Stops as soon as a round
    returns no tool calls, or *max_rounds* is hit either way — the caller always gets a
    message list ready for a final (non-tool-bound) structured-output call."""
    bound_model = model.bind_tools(tools)
    tools_by_name = {t.name: t for t in tools}
    history = list(messages)
    for _ in range(max_rounds):
        # A read-only tool with nothing to report (empty listing, no match) returns ""; some providers reject
        # an empty tool result, and this loop calls the model directly, outside the agent middleware stack.
        sendable = repair_tool_messages(history) or history
        ai_message = await clock.run(partial(bound_model.ainvoke, sendable))
        usage.add(ai_message)
        history.append(ai_message)
        if not isinstance(ai_message, AIMessage) or not ai_message.tool_calls:
            break
        logger.info("[SCAFFOLD] exploration round: %s", [(c["name"], c["args"]) for c in ai_message.tool_calls])
        for call in ai_message.tool_calls:
            tool_obj = tools_by_name.get(call["name"])
            if tool_obj is None:
                history.append(ToolMessage(content=f"Unknown tool: {call['name']!r}", tool_call_id=call["id"]))
                continue
            try:
                # Passing the whole ToolCall dict (not just call["args"]) is deliberate:
                # BaseTool.ainvoke recognizes that shape and wraps the result in a
                # ToolMessage carrying the matching tool_call_id itself.
                history.append(await tool_obj.ainvoke(call))
            except Exception as exc:  # fed back to the model as a tool result, not raised
                history.append(ToolMessage(content=f"Tool error: {exc}", tool_call_id=call["id"]))
    return history


async def agenerate_plan(
    model: BaseChatModel,
    messages: list[BaseMessage],
    schema: type[TModel],
    tools: list[BaseTool],
    *,
    timeout_seconds: float,
    max_exploration_rounds: int = MAX_EXPLORATION_ROUNDS,
    clock: ModelClock | None = None,
    usage: ModelUsage | None = None,
) -> TModel:
    """Single chokepoint for create/modify's model call: a bounded read-only tool exploration loop
    (see :func:`make_scaffold_tools`), then one structured call for the final *schema* plan.

    Model time comes out of *clock* (a fresh one of *timeout_seconds* when omitted); token use is added to
    *usage* when given.
    """
    if clock is None:
        clock = ModelClock(timeout_seconds)
    if usage is None:
        usage = ModelUsage()
    history = await _run_exploration_loop(
        model, messages, tools, max_rounds=max_exploration_rounds, clock=clock, usage=usage
    )
    # Some providers (e.g. Bedrock Converse) reject a structured-output call whose
    # conversation doesn't end on a user turn — the exploration loop can end on either
    # a ToolMessage (round cap hit mid tool-calls) or a bare AIMessage (model stopped
    # calling tools on its own), so always close with an explicit user turn.
    history = repair_tool_messages(history) or history
    history.append(HumanMessage(content="Now return your final answer as the structured plan."))
    structured = model.with_structured_output(schema, include_raw=True)
    # With include_raw=True the answer is always a dict of "raw", "parsed" and "parsing_error"; the stubs only
    # know the union with a pydantic model.
    result = cast("dict[str, Any]", await clock.run(partial(structured.ainvoke, history)))
    usage.add(result.get("raw"))
    parsed = result.get("parsed")
    if not isinstance(parsed, schema):
        raise ValueError(f"the model did not return a usable plan ({result.get('parsing_error') or 'empty output'})")
    return parsed
