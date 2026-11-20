"""Messages sent while an agent runs reach its next model call as ``HumanMessage``s.

The graph tests drive a real ``create_agent`` loop with a scripted model; the message is queued from inside the
tool (or the model call) the way a producer on another task would queue it mid-run.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Sequence
from typing import Any

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from abt.contracts.steering import (
    STEER_MARKER,
    SteeringChannel,
    SteeringMessage,
    current_steering_channel,
    is_steerable,
    steer,
    steering_scope,
)
from abt.infra.llm.constants import ABT_RUN_WARNING_BUDGET, ABT_RUN_WARNING_KEY
from abt.infra.llm.steering_middleware import SteeringMiddleware
from abt.infra.llm.structured_output_guard import _NUDGE_MARKER, _already_nudged
from abt.middleware.registry import order_middleware

THREAD = "slack:C1:1.0"


class _ScriptedModel(BaseChatModel):
    """Replays *responses* one per call, records what each call saw and runs *on_call* first."""

    responses: Sequence[BaseMessage] = []
    seen: list[list[BaseMessage]] = []
    on_call: Callable[[int], None] | None = None

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        index = len(self.seen)
        self.seen.append(list(messages))
        if self.on_call is not None:
            self.on_call(index)
        return ChatResult(generations=[ChatGeneration(message=self.responses[index])])

    @property
    def _llm_type(self) -> str:
        return "scripted"


def _call(name: str, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": {"x": "a"}, "id": call_id}])


def _shapes(messages: list[BaseMessage]) -> list[str]:
    return [f"{m.type}:{m.content}" for m in messages]


def _run(model: _ScriptedModel, tools: list[Any], *, thread: str | None = THREAD) -> dict[str, Any]:
    agent = create_agent(model, tools=tools, middleware=[SteeringMiddleware()], checkpointer=InMemorySaver())

    async def go() -> dict[str, Any]:
        with steering_scope(thread):
            return await agent.ainvoke(
                {"messages": [HumanMessage(content="why did signups drop?")]},
                {"configurable": {"thread_id": "t"}},
            )

    return asyncio.run(go())


def test_message_sent_during_a_tool_call_reaches_the_next_model_call() -> None:
    @tool
    def lookup(x: str) -> str:
        """Look something up."""
        assert steer(THREAD, SteeringMessage("I found it myself: the pricing change"))
        return "lookup result"

    model = _ScriptedModel(responses=[_call("lookup", "c1"), AIMessage(content="switching course")], seen=[])
    out = _run(model, [lookup])

    assert _shapes(model.seen[1]) == [
        "human:why did signups drop?",
        "ai:",
        "tool:lookup result",
        "human:I found it myself: the pricing change",
    ]
    steered = out["messages"][3]
    assert steered.additional_kwargs[STEER_MARKER] is True
    assert steered.id


def test_message_sent_during_the_final_answer_gets_another_model_call() -> None:
    model = _ScriptedModel(
        responses=[AIMessage(content="first answer"), AIMessage(content="second answer")],
        seen=[],
        on_call=lambda i: i == 0 and steer(THREAD, SteeringMessage("wait, one more thing")),
    )
    out = _run(model, [])

    assert len(model.seen) == 2
    assert model.seen[1][-1].content == "wait, one more thing"
    assert out["messages"][-1].content == "second answer"


def test_a_run_closed_by_a_limit_is_not_reopened() -> None:
    closing = AIMessage(content="out of budget", additional_kwargs={ABT_RUN_WARNING_KEY: ABT_RUN_WARNING_BUDGET})
    left: list[str] = []
    late = SteeringMessage("too late", on_undelivered=lambda: left.append("too late"))
    model = _ScriptedModel(responses=[closing], seen=[], on_call=lambda i: steer(THREAD, late))
    _run(model, [])

    assert len(model.seen) == 1
    assert left == ["too late"]


def test_several_messages_arrive_in_order_in_one_call() -> None:
    @tool
    def lookup(x: str) -> str:
        """Look something up."""
        steer(THREAD, SteeringMessage("first"))
        steer(THREAD, SteeringMessage("second"))
        return "r"

    model = _ScriptedModel(responses=[_call("lookup", "c1"), AIMessage(content="done")], seen=[])
    _run(model, [lookup])

    assert _shapes(model.seen[1])[-2:] == ["human:first", "human:second"]


def test_without_a_scope_the_middleware_does_nothing() -> None:
    model = _ScriptedModel(responses=[AIMessage(content="done")], seen=[])
    out = _run(model, [], thread=None)

    assert [m.type for m in out["messages"]] == ["human", "ai"]


def test_steer_reaches_only_the_run_that_owns_the_thread() -> None:
    assert not steer("nobody", SteeringMessage("hi"))
    assert not is_steerable(THREAD)
    with steering_scope(THREAD) as channel:
        assert is_steerable(THREAD)
        assert not steer("other-thread", SteeringMessage("hi"))
        assert steer(THREAD, SteeringMessage("hi"))
        assert channel is not None and channel.has_pending(THREAD)
    assert not is_steerable(THREAD)
    assert not steer(THREAD, SteeringMessage("late"))


def test_nested_scopes_share_the_outer_channel() -> None:
    with steering_scope(THREAD) as outer:
        with steering_scope(f"{THREAD}::node") as inner:
            assert inner is outer
            assert not is_steerable(f"{THREAD}::node")
        assert is_steerable(THREAD)


def test_a_second_run_on_an_owned_thread_is_not_steerable() -> None:
    results: list[SteeringChannel | None] = []

    def other_run() -> None:
        with steering_scope(THREAD) as second:
            results.append(second)

    with steering_scope(THREAD) as first:
        # A thread starts from an empty context, like a run that is not nested in the first one.
        worker = threading.Thread(target=other_run)
        worker.start()
        worker.join()
        assert first is not None
        assert results == [None]
        assert is_steerable(THREAD)


def test_scope_without_a_thread_id_opens_nothing() -> None:
    with steering_scope(None) as channel:
        assert channel is None
        assert current_steering_channel.get() is None


def test_messages_never_drained_are_handed_back_when_the_run_ends() -> None:
    redelivered: list[str] = []
    with steering_scope(THREAD):
        steer(THREAD, SteeringMessage("a", on_undelivered=lambda: redelivered.append("a")))
        steer(THREAD, SteeringMessage("b", on_undelivered=lambda: redelivered.append("b")))
        assert redelivered == []
    assert redelivered == ["a", "b"]


def test_a_failing_redelivery_does_not_stop_the_rest() -> None:
    redelivered: list[str] = []

    def boom() -> None:
        raise RuntimeError("boom")

    with steering_scope(THREAD):
        steer(THREAD, SteeringMessage("a", on_undelivered=boom))
        steer(THREAD, SteeringMessage("b", on_undelivered=lambda: redelivered.append("b")))
    assert redelivered == ["b"]


def test_a_steered_message_does_not_reset_the_structured_output_nudge() -> None:
    nudge = HumanMessage(content="call the schema tool", additional_kwargs={_NUDGE_MARKER: True})
    steered = HumanMessage(content="and also this", additional_kwargs={STEER_MARKER: True})

    assert _already_nudged([HumanMessage(content="q"), AIMessage(content="prose"), nudge, steered])


def test_steering_is_ordered_before_the_middleware_that_inspect_messages() -> None:
    names = ["loop_detection", "token_budget", "compaction", "steering"]
    ordered = [next(iter(e)) for e in order_middleware([{n: {}} for n in names])]
    assert ordered.index("steering") < ordered.index("compaction") < ordered.index("token_budget")
    assert ordered.index("token_budget") < ordered.index("loop_detection")


class _Route(BaseModel):
    route: str


def _route_call(route: str, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "_Route", "args": {"route": route}, "id": call_id}])


def test_message_sent_during_a_structured_answer_reaches_the_agent_before_it_ends() -> None:
    """A router that classifies in one call must still see a correction sent while it was answering."""
    model = _ScriptedModel(
        responses=[_route_call("a", "c1"), _route_call("b", "c2")],
        seen=[],
        on_call=lambda i: i == 0 and steer(THREAD, SteeringMessage("it is about bananas, route b")),
    )
    agent = create_agent(
        model,
        tools=[],
        middleware=[SteeringMiddleware()],
        response_format=ToolStrategy(_Route),
        checkpointer=InMemorySaver(),
    )

    async def go() -> dict[str, Any]:
        with steering_scope(THREAD):
            return await agent.ainvoke(
                {"messages": [HumanMessage(content="apples?")]}, {"configurable": {"thread_id": "t"}}
            )

    out = asyncio.run(go())

    assert len(model.seen) == 2
    assert model.seen[1][-1].content == "it is about bananas, route b"
    assert out["structured_response"].route == "b"


def test_a_structured_answer_with_nothing_pending_ends_the_run() -> None:
    model = _ScriptedModel(responses=[_route_call("a", "c1")], seen=[])
    agent = create_agent(model, tools=[], middleware=[SteeringMiddleware()], response_format=ToolStrategy(_Route))

    async def go() -> dict[str, Any]:
        with steering_scope(THREAD):
            return await agent.ainvoke({"messages": [HumanMessage(content="apples?")]})

    assert asyncio.run(go())["structured_response"].route == "a"
    assert len(model.seen) == 1


def test_every_agent_running_in_parallel_reads_the_message() -> None:
    with steering_scope(THREAD) as channel:
        assert channel is not None
        with steering_scope(f"{THREAD}::a"), steering_scope(f"{THREAD}::b"):
            steer(THREAD, SteeringMessage("stop"))
            assert [m.text for m in channel.drain(f"{THREAD}::a")] == ["stop"]
            assert [m.text for m in channel.drain(f"{THREAD}::b")] == ["stop"]
            assert channel.drain(f"{THREAD}::a") == []


def test_a_node_that_starts_later_does_not_replay_what_an_earlier_one_read() -> None:
    with steering_scope(THREAD) as channel:
        assert channel is not None
        with steering_scope(f"{THREAD}::a"):
            steer(THREAD, SteeringMessage("stop"))
            assert [m.text for m in channel.drain(f"{THREAD}::a")] == ["stop"]
        with steering_scope(f"{THREAD}::b"):
            assert channel.drain(f"{THREAD}::b") == []


def test_a_message_no_node_could_read_goes_to_the_next_node_that_can() -> None:
    redelivered: list[str] = []
    with steering_scope(THREAD) as channel:
        assert channel is not None
        steer(THREAD, SteeringMessage("stop", on_undelivered=lambda: redelivered.append("stop")))
        with steering_scope(f"{THREAD}::later"):
            assert [m.text for m in channel.drain(f"{THREAD}::later")] == ["stop"]
    assert redelivered == []


def test_a_message_read_by_someone_is_not_handed_back_when_the_run_ends() -> None:
    redelivered: list[str] = []
    with steering_scope(THREAD) as channel:
        assert channel is not None
        steer(THREAD, SteeringMessage("read", on_undelivered=lambda: redelivered.append("read")))
        channel.drain(THREAD)
    assert redelivered == []


def test_the_sender_hears_once_when_the_first_agent_reads_a_message() -> None:
    heard: list[str] = []
    with steering_scope(THREAD) as channel:
        assert channel is not None
        with steering_scope(f"{THREAD}::a"), steering_scope(f"{THREAD}::b"):
            steer(THREAD, SteeringMessage("stop", on_delivered=lambda: heard.append("read")))
            assert heard == []
            channel.drain(f"{THREAD}::a")
            channel.drain(f"{THREAD}::b")
    assert heard == ["read"]
