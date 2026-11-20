"""A rubric grader must never change what the run answered.

The grader is an inner graph (``RubricMiddleware.after_agent:<id>``) that streams its own
``model`` node. These tests drive a *real* ``create_agent`` graph with the real
``RubricMiddleware`` and scripted models through the same ``astream(subgraphs=True)`` loop
``run_agent_stream`` uses, so a LangGraph/deepagents change to that namespace or to the
grader's output strategy fails here, not as an ``Empty response`` in production.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from abt.infra.rubric import RubricSettings, build_rubric_middleware
from abt.infra.stream_adapter import StreamRunState, apply_stream_chunk, finalize_stream_text
from abt.output.sink import NullRunOutputSink


class _Scripted(BaseChatModel):
    """Replays *responses* one per model call, repeating the last."""

    responses: Sequence[BaseMessage] = []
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


def _verdict(passed: bool) -> AIMessage:
    """The grader's ``GraderResponse`` as a tool call (``ToolStrategy``)."""
    criterion = {"name": "is done", "passed": passed} if passed else {"name": "is done", "passed": False, "gap": "x"}
    args = {"result": "satisfied" if passed else "needs_revision", "explanation": "e", "criteria": [criterion]}
    return AIMessage(content="", tool_calls=[{"name": "GraderResponse", "args": args, "id": "g1"}])


async def _run(answers: list[str], verdicts: list[bool], *, max_iterations: int) -> tuple[StreamRunState, list[str]]:
    main = _Scripted(responses=[AIMessage(content=a) for a in answers])
    grader = _Scripted(responses=[_verdict(v) for v in verdicts])
    middleware = build_rubric_middleware(
        RubricSettings(rubric="1. Is it done?", max_iterations=max_iterations), model=grader
    )
    agent = create_agent(model=main, tools=[], middleware=middleware)
    state, sink, namespaces = StreamRunState(), NullRunOutputSink(), []
    async for chunk in agent.astream(
        {"messages": [HumanMessage(content="go")]},
        stream_mode=["messages", "updates", "custom"],
        subgraphs=True,
        version="v2",
    ):
        namespaces.extend(s for s in chunk.get("ns") or () if isinstance(s, str))
        apply_stream_chunk(chunk, state, sink)
    return state, namespaces


@pytest.mark.asyncio
async def test_satisfied_grader_keeps_the_answer() -> None:
    state, namespaces = await _run(["The answer."], [True], max_iterations=1)
    assert any("after_agent" in ns for ns in namespaces), "the grader sub-graph must stream (premise of this test)"
    assert state.had_text
    assert finalize_stream_text(state)[0] == "The answer."


@pytest.mark.asyncio
async def test_exhausted_iterations_keep_the_last_draft() -> None:
    """Grader says needs_revision with no iterations left."""
    state, _ = await _run(["The draft."], [False], max_iterations=1)
    assert state.had_text
    assert finalize_stream_text(state)[0] == "The draft."


@pytest.mark.asyncio
async def test_revision_returns_only_the_revised_answer() -> None:
    state, _ = await _run(["First draft.", "Revised answer."], [False, True], max_iterations=3)
    assert state.had_text
    assert finalize_stream_text(state)[0] == "Revised answer."


@pytest.mark.asyncio
async def test_grader_verdict_never_reaches_the_text() -> None:
    state, _ = await _run(["The answer."], [False], max_iterations=1)
    text = finalize_stream_text(state)[0]
    assert "GraderResponse" not in text
    assert "needs_revision" not in text
