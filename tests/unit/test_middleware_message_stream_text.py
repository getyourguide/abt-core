"""A message a middleware appends after the final answer must not discard that answer.

A hook that appends a ``HumanMessage`` once the structured answer exists, without ``jump_to``,
lets the graph end: the model never sees it. The run still answered. The test drives a real
``create_agent`` graph through the same ``astream(subgraphs=True)`` loop ``run_agent_stream`` uses.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from pydantic import BaseModel

from abt.infra.stream_adapter import StreamRunState, apply_stream_chunk, finalize_stream_text
from abt.output.sink import NullRunOutputSink


class _Out(BaseModel):
    message: str


class _Scripted(BaseChatModel):
    """Replays *responses* one per model call, repeating the last."""

    responses: Sequence[BaseMessage]
    calls: int = 0

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Scripted:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        msg = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "scripted"


class _AppendNudge(AgentMiddleware):
    """``after_model`` hook that appends a message and lets the graph end."""

    def after_model(self, state: Any, runtime: Any) -> dict[str, Any]:
        return {"messages": [HumanMessage(content="nudge")]}


class _NudgeOnce(AgentMiddleware):
    """``after_model`` hook that sends the first answer back to the model with a revision request."""

    def __init__(self) -> None:
        super().__init__()
        self._sent = False

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        if self._sent:
            return None
        self._sent = True
        return {"messages": [HumanMessage(content="revise")], "jump_to": "model"}


class _InjectBeforeModel(AgentMiddleware):
    """``before_model`` hook that appends a message on every model call and lets the graph continue
    (the shape of the run-timeout synthesis request and the call-budget nudge)."""

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any]:
        return {"messages": [HumanMessage(content="wrap up")]}


@tool
def _lookup(query: str) -> str:
    """Look something up."""
    return "found"


def _answer(text: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "_Out", "args": {"message": text}, "id": f"o-{text}"}])


async def _run(middleware: AgentMiddleware, answers: list[str]) -> StreamRunState:
    model = _Scripted(responses=[_answer(a) for a in answers])
    agent = create_agent(model=model, tools=[], middleware=[middleware], response_format=ToolStrategy(_Out))
    state, sink = StreamRunState(), NullRunOutputSink()
    state.output_schema_tool_name = "_Out"
    async for chunk in agent.astream(
        {"messages": [HumanMessage(content="go")]},
        stream_mode=["messages", "updates"],
        subgraphs=True,
        version="v2",
    ):
        apply_stream_chunk(chunk, state, sink)
    return state


@pytest.mark.asyncio
async def test_message_appended_after_the_structured_answer_keeps_it() -> None:
    state = await _run(_AppendNudge(), ["first"])
    assert state.had_text
    assert finalize_stream_text(state)[0] == '{"message":"first"}'


@pytest.mark.asyncio
async def test_jump_back_to_the_model_still_replaces_the_answer() -> None:
    state = await _run(_NudgeOnce(), ["first", "second"])
    assert state.had_text
    assert finalize_stream_text(state)[0] == '{"message":"second"}'


@pytest.mark.asyncio
async def test_message_injected_before_a_model_turn_leaves_only_the_final_answer() -> None:
    """Counterpart for hooks that inject without ``jump_to``: the tool-calling turn already dropped its
    narration, so the final answer is the whole text, with no narration glued in front of it."""
    model = _Scripted(
        responses=[
            AIMessage(content="Let me look.", tool_calls=[{"name": "_lookup", "args": {"query": "q"}, "id": "t1"}]),
            AIMessage(content="The final answer."),
        ]
    )
    agent = create_agent(model=model, tools=[_lookup], middleware=[_InjectBeforeModel()])
    state, sink = StreamRunState(), NullRunOutputSink()
    async for chunk in agent.astream(
        {"messages": [HumanMessage(content="go")]},
        stream_mode=["messages", "updates"],
        subgraphs=True,
        version="v2",
    ):
        apply_stream_chunk(chunk, state, sink)
    assert state.had_text
    assert finalize_stream_text(state)[0] == "The final answer."
