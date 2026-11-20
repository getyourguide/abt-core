"""One-shot recovery when a ``ToolStrategy`` agent ends its run in prose instead of the schema tool call.

``ToolStrategy`` binds the schema as a forced tool call, but providers drop the force in some
configurations (the Anthropic API rejects it with extended thinking, so ``langchain-anthropic`` and
``langchain-aws`` downgrade it to ``auto``), so the model may answer in plain text instead. LangChain only
loops back for that on an agent with no tools (``model_to_model``); with tools, a turn without tool calls
ends the graph (``model_to_tools``) with ``structured_response=None``, and the run then fails output-schema
validation although the answer is sitting in the prose. ``handle_errors`` does not help — it repairs
*invalid arguments* to a schema call the model actually made (see
:mod:`abt.infra.llm.structured_output_repair`).

This guard answers the prose turn with a short instruction to call the schema tool, once, and loops the
graph back to the model. It is an ``after_model`` hook with ``jump_to="model"`` rather than a
``wrap_model_call`` that calls the handler a second time, because the run's guardrails live in graph
hooks: re-entering the graph runs ``before_model`` (the model-call limit and its accounting) and
``after_model`` (the token budget) for the retry like for any other call, and a limit that is already
spent ends the run as it would have. If the retry is prose again the run ends as before.

The hook reads only graph state, so it holds for every strategy that can end on a text turn: ``ToolStrategy``,
and ``strict_tools: true`` on a model whose profile has no native structured output (``AutoStrategy`` falls back
to ``ToolStrategy`` there). Under ``ProviderStrategy`` LangChain raises on an unparseable turn before any
``after_model`` hook runs, so there is nothing to recover — and the hook is one more graph step per call, so
:func:`abt.runtime.agent_factory._can_end_in_prose` leaves it off those agents.
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage

from abt.contracts.steering import STEER_MARKER
from abt.infra.llm.constants import ABT_RUN_WARNING_KEY
from abt.log import get_logger

logger = get_logger(__name__)

#: Marks the instruction this guard adds, so a retry is recognised as one — in state, because a
#: middleware instance outlives a run (a checkpointed thread, ``abt watch``).
_NUDGE_MARKER = "abt_structured_output_guard"


def _is_nudge(message: Any) -> bool:
    return isinstance(message, HumanMessage) and bool((message.additional_kwargs or {}).get(_NUDGE_MARKER))


def _already_nudged(messages: list[Any]) -> bool:
    """Whether this user turn already got the instruction: scan back to the last human message.

    A steering message is part of the turn it arrived in, not a new one, so it is looked past.
    """
    for message in reversed(messages):
        if isinstance(message, HumanMessage) and not (message.additional_kwargs or {}).get(STEER_MARKER):
            return _is_nudge(message)
    return False


def _last_ai(messages: list[Any]) -> AIMessage | None:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return message
    return None


class StructuredOutputGuardMiddleware(AgentMiddleware):
    """Ask once for the ``output_schema`` tool call when a model turn ends in prose instead."""

    def __init__(self, *, tool_name: str) -> None:
        super().__init__()
        self._nudge_text = (
            "Your last reply was plain text, so it was not recorded as your answer. "
            f"Give your final answer now by calling the `{tool_name}` tool; do not reply in text."
        )

    def _recover(self, state: Any) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last = _last_ai(messages)
        # A limit or budget that ended the run tags its own closing message; that is not a prose slip.
        if last is None or (last.additional_kwargs or {}).get(ABT_RUN_WARNING_KEY):
            return None
        nudged = _already_nudged(messages)
        if state.get("structured_response") is not None:
            if nudged:
                logger.warning("[STRUCTURED_OUTPUT_GUARD] recovered: the retry called the schema tool")
            return None
        if last.tool_calls:
            return None
        if nudged:
            logger.warning("[STRUCTURED_OUTPUT_GUARD] the retry was prose again; ending the run as before")
            return None
        logger.warning("[STRUCTURED_OUTPUT_GUARD] final turn was prose, not the schema tool call; asking for it once")
        nudge = HumanMessage(content=self._nudge_text, additional_kwargs={_NUDGE_MARKER: True})
        return {"messages": [nudge], "jump_to": "model"}

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self._recover(state)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self._recover(state)


__all__ = ["StructuredOutputGuardMiddleware"]
