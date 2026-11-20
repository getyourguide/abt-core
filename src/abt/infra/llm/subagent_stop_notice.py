"""Gives a guard-stopped subagent a closing message its parent can read.

A guard that ends a run (:mod:`abt.infra.llm.run_stop`) leaves the closing ``AIMessage`` empty unless a
synthesis model wrote one, and the stop reason travels as metadata a stream consumer reads. A subagent has no
such consumer: deepagents hands its last message's text to the parent as the ``task`` result, so an empty one
reads as a finished, empty answer. This writes one fixed sentence, naming the kind of stop and nothing of the
guard's diagnostics, so the parent knows the work is partial.
"""

from __future__ import annotations

from typing import Any, override

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage

from abt.infra.llm.constants import ABT_RUN_WARNING_BUDGET, ABT_RUN_WARNING_LOOP, ABT_RUN_WARNING_TIMEOUT
from abt.infra.llm.run_stop import stop_from_message

_CAUSES = {
    ABT_RUN_WARNING_BUDGET: "its token or model-call budget ran out",
    ABT_RUN_WARNING_LOOP: "it was repeating itself",
    ABT_RUN_WARNING_TIMEOUT: "its time limit passed",
}


def _notice(kind: str) -> str:
    cause = _CAUSES.get(kind, "a run guardrail ended it")
    return f"This subagent stopped before finishing because {cause}, so it has no complete result."


class SubagentStopNoticeMiddleware(AgentMiddleware):
    """Fills in the closing message of a guard-stopped run that has no text."""

    @property
    def name(self) -> str:
        return "SubagentStopNoticeMiddleware"

    @override
    def after_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls or str(last.text).strip():
            return None
        stop = stop_from_message(last)
        if stop is None:
            return None
        # Same id: the reducer replaces the empty closing message instead of appending after it.
        return {"messages": [last.model_copy(update={"content": _notice(stop.kind)})]}

    @override
    async def aafter_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.after_agent(state, runtime)
