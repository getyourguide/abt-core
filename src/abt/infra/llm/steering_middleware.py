"""Deliver messages sent while an agent runs as ``HumanMessage``s at its next model call.

``before_model`` runs after the tools node has answered every tool call of the previous model turn, so a
``HumanMessage`` appended there never lands between an ``AIMessage``'s tool calls and their results
(providers reject that). A message that arrives while the model is writing its final answer has no later
``before_model`` to meet, so ``after_model`` loops the graph back to the model instead (a ``ToolStrategy`` agent's
final answer is its schema tool call, answered by the model node itself); the model call limit and token budget
still apply to that extra turn like to any other.

The channel comes from :data:`abt.contracts.steering.current_steering_channel`, bound per run by
:func:`abt.contracts.steering.steering_scope`; outside a scope the middleware does nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.config import get_config

from abt.contracts.steering import STEER_MARKER, current_steering_channel
from abt.infra.llm.constants import ABT_RUN_WARNING_KEY
from abt.log import get_logger

logger = get_logger(__name__)


def _reader() -> str:
    """Who is reading: the graph's thread id, plus the subagent call when the model call is inside one.

    A workflow node's thread id is the one its scope registered, so a node is counted as a recipient from
    the moment it starts. A subagent that declares ``steering`` is a reader of its own, so the supervisor
    still gets the message once the subagent returns.
    """
    try:
        configurable = get_config().get("configurable") or {}
    except RuntimeError:
        return ""
    # The last segment is this middleware's own graph node; what precedes it is the enclosing subagent call.
    nested = "|".join(str(configurable.get("checkpoint_ns") or "").split("|")[:-1])
    thread = str(configurable.get("thread_id") or "")
    return f"{thread}|{nested}" if nested else thread


def _drain() -> list[HumanMessage]:
    channel = current_steering_channel.get()
    if channel is None:
        return []
    texts = [m.text for m in channel.drain(_reader())]
    if texts:
        logger.info("Steering: showing the model %d message(s) sent while it was working", len(texts))
    # A fresh id per message: ``add_messages`` replaces a message whose id it already holds.
    return [HumanMessage(content=t, id=uuid.uuid4().hex, additional_kwargs={STEER_MARKER: True}) for t in texts]


def _ends_run(state: Any) -> bool:
    """Whether the model's last turn is an answer the graph would end on."""
    messages = state.get("messages") or []
    last = messages[-1] if messages else None
    if isinstance(last, ToolMessage):
        # ``ToolStrategy`` answers the output-schema call inside the model node, so the run ends on that
        # tool result; any other tool result is followed by a model call, never by this hook.
        return state.get("structured_response") is not None
    if not isinstance(last, AIMessage) or last.tool_calls:
        return False
    # A limit or budget that closed the run tags its own message; steering must not reopen it.
    return not (last.additional_kwargs or {}).get(ABT_RUN_WARNING_KEY)


class SteeringMiddleware(AgentMiddleware):
    """Show the model messages the user sent while it was working."""

    #: Every agent gets it (``abt.middleware.resolver.framework_default_middleware``), so its two graph nodes
    #: per model round-trip are the framework's cost: ``recursion_limit`` is counted without them
    #: (``abt.runtime.recursion_floor``) and widened at run time by the same amount.
    framework_owned = True

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        messages = _drain()
        return {"messages": messages} if messages else None

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_model(state, runtime)

    def _reopen(self, state: Any) -> dict[str, Any] | None:
        channel = current_steering_channel.get()
        if channel is None or not channel.has_pending(_reader()) or not _ends_run(state):
            return None
        messages = _drain()
        return {"messages": messages, "jump_to": "model"} if messages else None

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self._reopen(state)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self._reopen(state)


__all__ = ["SteeringMiddleware"]
