"""Tests for task recursion recovery wrapper."""

from __future__ import annotations

import json

import pytest

from abt.runtime.task_recursion_wrapper import _extract_partial_findings, _partial_json


def test_extract_partial_findings_prefers_ai_and_tool_messages() -> None:
    from langchain_core.messages import AIMessage, ToolMessage

    msgs = [
        ToolMessage(content="cloned acme/data-warehouse", name="clone_repo", tool_call_id="1"),
        AIMessage(content="gh pr view 2654: Restore USE_SCHEMA"),
        ToolMessage(content="", name="git_exec", tool_call_id="2"),
    ]
    findings = _extract_partial_findings(msgs, n=5)
    assert len(findings) == 2
    assert "clone_repo" in findings[0]
    assert "2654" in findings[1]


def test_partial_json_always_valid_even_when_oversized() -> None:
    huge = ["x" * 2000 for _ in range(10)]
    text = _partial_json(subagent_type="permission-specialist", findings=huge)
    payload = json.loads(text)
    assert payload["status"] == "partial"
    assert len(text) <= 4096


def _looping_graph():
    from langchain_core.messages import AIMessage
    from langgraph.graph import END, MessagesState, StateGraph

    graph = StateGraph(MessagesState)
    graph.add_node("step", lambda state: {"messages": [AIMessage(content=f"step {len(state['messages'])}")]})
    graph.set_entry_point("step")
    graph.add_conditional_edges("step", lambda state: "step", {"step": "step", END: END})
    return graph.compile()


async def test_a_function_runnable_subagent_is_called_as_is() -> None:
    """A remote loom agent is a ``RunnableLambda``: it has no ``stream_mode`` to honour."""
    from langchain_core.messages import AIMessage
    from langchain_core.runnables import RunnableLambda

    from abt.runtime.task_recursion_wrapper import _CapturingRunnable

    async def remote(state: dict) -> dict:
        return {"messages": [AIMessage(content=f"done: {state['task']}")]}

    wrapped = _CapturingRunnable(RunnableLambda(remote), "remote-agent")

    out = await wrapped.ainvoke({"task": "go"})

    assert out["messages"][-1].content == "done: go"


def test_a_function_runnable_subagent_is_invoked_as_is_synchronously() -> None:
    from langchain_core.runnables import RunnableLambda

    from abt.runtime.task_recursion_wrapper import _CapturingRunnable

    wrapped = _CapturingRunnable(RunnableLambda(lambda state: {"echo": state["task"]}), "remote-agent")

    assert wrapped.invoke({"task": "go"}) == {"echo": "go"}


async def test_a_graph_subagent_still_hands_over_its_partial_history_on_recursion_error() -> None:
    from langgraph.errors import GraphRecursionError

    from abt.runtime.task_recursion_wrapper import _CapturingRunnable, _partial_capture

    holder: dict = {}
    token = _partial_capture.set(holder)
    try:
        with pytest.raises(GraphRecursionError):
            await _CapturingRunnable(_looping_graph(), "loop").ainvoke(
                {"messages": [("user", "hi")]}, {"recursion_limit": 4}
            )
    finally:
        _partial_capture.reset(token)

    assert holder["subagent"] == "loop"
    assert any("step" in str(m.content) for m in holder["messages"])


def test_a_graph_subagent_still_hands_over_its_partial_history_synchronously() -> None:
    from langgraph.errors import GraphRecursionError

    from abt.runtime.task_recursion_wrapper import _CapturingRunnable, _partial_capture

    holder: dict = {}
    token = _partial_capture.set(holder)
    try:
        with pytest.raises(GraphRecursionError):
            _CapturingRunnable(_looping_graph(), "loop").invoke({"messages": [("user", "hi")]}, {"recursion_limit": 4})
    finally:
        _partial_capture.reset(token)

    assert holder["subagent"] == "loop"
    assert holder["messages"]
