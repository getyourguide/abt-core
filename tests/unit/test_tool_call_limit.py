"""Tests for ToolCallLimitMiddleware."""

from __future__ import annotations

from typing import Annotated, Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import InjectedToolCallId
from langgraph.types import Command

from abt.infra.llm.tool_call_limit import ToolCallLimitMiddleware, _used_this_turn

# All-mocked request/handler below; see tests/integration/test_middleware_e2e_smoke.py for real-compiled-graph coverage.


def _make_request(tool_name: str, call_id: str = "c1"):
    req = MagicMock()
    req.tool_call = {"name": tool_name, "args": {}, "id": call_id}
    return req


class TestToolCallLimitMiddleware:
    def test_name(self):
        assert ToolCallLimitMiddleware({}).name == "ToolCallLimitMiddleware"

    def test_ignores_non_zero_positive_limits_only(self):
        mw = ToolCallLimitMiddleware({"search": 0, "grep": -1, "read_file": 3})
        assert mw._limits == {"read_file": 3}

    def test_passes_through_under_limit(self):
        mw = ToolCallLimitMiddleware({"search": 2})
        handler = MagicMock(return_value="ok")
        for _ in range(2):
            result = mw.wrap_tool_call(_make_request("search"), handler)
            assert result == "ok"
        assert handler.call_count == 2

    def test_short_circuits_over_limit(self):
        mw = ToolCallLimitMiddleware({"search": 2})
        handler = MagicMock(return_value="ok")
        for _ in range(2):
            mw.wrap_tool_call(_make_request("search"), handler)

        result = mw.wrap_tool_call(_make_request("search", call_id="c3"), handler)

        assert handler.call_count == 2  # third call never reached the real tool
        assert result.tool_call_id == "c3"
        assert result.status == "error"
        assert "search" in result.content

    def test_unrelated_tool_not_limited(self):
        mw = ToolCallLimitMiddleware({"search": 1})
        handler = MagicMock(return_value="ok")
        for _ in range(5):
            result = mw.wrap_tool_call(_make_request("grep"), handler)
            assert result == "ok"
        assert handler.call_count == 5

    @pytest.mark.asyncio
    async def test_awrap_short_circuits_over_limit(self):
        mw = ToolCallLimitMiddleware({"search": 1})

        async def handler(_req):
            return "ok"

        await mw.awrap_tool_call(_make_request("search"), handler)
        result = await mw.awrap_tool_call(_make_request("search", call_id="c2"), handler)

        assert result.tool_call_id == "c2"
        assert result.status == "error"

    def test_cache_hits_do_not_count_toward_limit(self):
        from langchain_core.messages import ToolMessage

        from abt.infra.llm.tool_result_cache import CACHE_HIT_MARKER

        mw = ToolCallLimitMiddleware({"search": 1})
        cached_result = ToolMessage(content=f"{CACHE_HIT_MARKER}\nold data", tool_call_id="c1")
        handler = MagicMock(return_value=cached_result)

        for i in range(5):
            result = mw.wrap_tool_call(_make_request("search", call_id=f"c{i}"), handler)
            assert result is cached_result

        assert handler.call_count == 5  # never blocked — none of the calls counted

    @pytest.mark.asyncio
    async def test_awrap_cache_hits_do_not_count_toward_limit(self):
        from langchain_core.messages import ToolMessage

        from abt.infra.llm.tool_result_cache import CACHE_HIT_MARKER

        mw = ToolCallLimitMiddleware({"search": 1})
        cached_result = ToolMessage(content=f"{CACHE_HIT_MARKER}\nold data", tool_call_id="c1")

        async def handler(_req):
            return cached_result

        for i in range(3):
            result = await mw.awrap_tool_call(_make_request("search", call_id=f"c{i}"), handler)
            assert result is cached_result


class TestParallelCalls:
    """`ToolNode` runs the calls of one model step concurrently: the limit must hold across them."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("limit", "calls"), [(1, 5), (2, 5), (3, 3)])
    async def test_concurrent_async_calls_never_exceed_the_limit(self, limit, calls):
        import asyncio

        mw = ToolCallLimitMiddleware({"search": limit})
        executed = 0

        async def handler(_req):
            nonlocal executed
            executed += 1
            await asyncio.sleep(0.01)  # a real tool awaits I/O here
            return "ok"

        results = await asyncio.gather(
            *(mw.awrap_tool_call(_make_request("search", call_id=f"c{i}"), handler) for i in range(calls))
        )

        assert executed == min(limit, calls)
        assert sum(getattr(r, "status", None) == "error" for r in results) == calls - executed

    @pytest.mark.parametrize(("limit", "calls"), [(1, 8), (3, 8)])
    def test_concurrent_threads_never_exceed_the_limit(self, limit, calls):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor

        mw = ToolCallLimitMiddleware({"search": limit})
        executed = 0
        executed_lock = threading.Lock()
        start = threading.Barrier(calls)

        def handler(_req):
            nonlocal executed
            with executed_lock:
                executed += 1
            time.sleep(0.02)
            return "ok"

        def call(i):
            start.wait()  # release every caller at once so they race for the slot
            return mw.wrap_tool_call(_make_request("search", call_id=f"c{i}"), handler)

        with ThreadPoolExecutor(max_workers=calls) as pool:
            results = list(pool.map(call, range(calls)))

        assert executed == limit
        assert sum(getattr(r, "status", None) == "error" for r in results) == calls - limit

    @pytest.mark.asyncio
    async def test_a_full_limit_stays_full_after_blocked_parallel_calls(self):
        import asyncio

        mw = ToolCallLimitMiddleware({"search": 1})

        async def handler(_req):
            await asyncio.sleep(0.01)
            return "ok"

        await asyncio.gather(*(mw.awrap_tool_call(_make_request("search"), handler) for _ in range(4)))
        late = await mw.awrap_tool_call(_make_request("search", call_id="late"), handler)

        assert late.status == "error"


class TestWhatCounts:
    """A slot is used by a call that reached the tool: it returned, or it raised."""

    @staticmethod
    def _raising(counter):
        def boom(_req):
            counter.append(1)
            raise RuntimeError("tool failed")

        return boom

    def test_a_call_that_raises_keeps_its_slot(self):
        ran: list[int] = []
        mw = ToolCallLimitMiddleware({"search": 1})
        boom = self._raising(ran)

        with pytest.raises(RuntimeError):
            mw.wrap_tool_call(_make_request("search", call_id="c1"), boom)
        blocked = mw.wrap_tool_call(_make_request("search", call_id="c2"), boom)

        assert len(ran) == 1
        assert blocked.status == "error"
        assert "per-run limit" in blocked.content

    @pytest.mark.asyncio
    async def test_a_call_that_raises_keeps_its_slot_async(self):
        ran: list[int] = []
        mw = ToolCallLimitMiddleware({"search": 1})

        async def boom(_req):
            ran.append(1)
            raise RuntimeError("tool failed")

        with pytest.raises(RuntimeError):
            await mw.awrap_tool_call(_make_request("search", call_id="c1"), boom)
        blocked = await mw.awrap_tool_call(_make_request("search", call_id="c2"), boom)

        assert len(ran) == 1
        assert blocked.status == "error"

    def test_an_always_raising_tool_is_capped_at_the_limit(self):
        ran: list[int] = []
        mw = ToolCallLimitMiddleware({"search": 2})
        boom = self._raising(ran)

        for i in range(6):
            try:
                mw.wrap_tool_call(_make_request("search", call_id=f"c{i}"), boom)
            except RuntimeError:
                pass

        assert len(ran) == 2

    def test_retries_of_a_raised_call_share_its_slot(self):
        """`tool_retry` re-invokes the handler with the same call id: that is one call, not three."""
        attempts: list[int] = []
        mw = ToolCallLimitMiddleware({"search": 1})

        def flaky(_req):
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("transient")
            return "ok"

        for _ in range(3):
            try:
                assert mw.wrap_tool_call(_make_request("search", call_id="c1"), flaky) == "ok"
            except RuntimeError:
                pass
        blocked = mw.wrap_tool_call(_make_request("search", call_id="c2"), flaky)

        assert len(attempts) == 3
        assert blocked.status == "error"

    def test_a_retry_that_keeps_failing_is_never_blocked_by_its_own_slot(self):
        ran: list[int] = []
        mw = ToolCallLimitMiddleware({"search": 1})
        boom = self._raising(ran)

        for _ in range(4):
            with pytest.raises(RuntimeError):
                mw.wrap_tool_call(_make_request("search", call_id="c1"), boom)

        assert len(ran) == 4

    def test_distinct_calls_that_share_an_id_each_count(self):
        """Only a *raised* attempt makes the next one a retry; a call that returned is finished."""
        mw = ToolCallLimitMiddleware({"search": 1})
        handler = MagicMock(return_value="ok")

        assert mw.wrap_tool_call(_make_request("search", call_id="same"), handler) == "ok"
        blocked = mw.wrap_tool_call(_make_request("search", call_id="same"), handler)

        assert handler.call_count == 1
        assert blocked.status == "error"

    def test_an_interrupted_call_gives_its_slot_back(self):
        """It re-runs after the resume, and counts then."""
        from langgraph.errors import GraphInterrupt

        mw = ToolCallLimitMiddleware({"search": 1})

        def interrupted(_req):
            raise GraphInterrupt()

        with pytest.raises(GraphInterrupt):
            mw.wrap_tool_call(_make_request("search", call_id="c1"), interrupted)

        assert mw.wrap_tool_call(_make_request("search", call_id="c1"), MagicMock(return_value="ok")) == "ok"

    @pytest.mark.asyncio
    async def test_a_cancelled_call_gives_its_slot_back(self):
        import asyncio

        mw = ToolCallLimitMiddleware({"search": 1})
        started = asyncio.Event()

        async def hang(_req):
            started.set()
            await asyncio.sleep(60)

        async def fine(_req):
            return "ok"

        task = asyncio.create_task(mw.awrap_tool_call(_make_request("search"), hang))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await mw.awrap_tool_call(_make_request("search"), fine) == "ok"

    @pytest.mark.asyncio
    async def test_a_returned_error_message_counts(self):
        """A tool that reports failure through its ToolMessage ran: it uses its slot."""
        from langchain_core.messages import ToolMessage

        mw = ToolCallLimitMiddleware({"search": 1})

        async def failing(_req):
            return ToolMessage(content="no results", tool_call_id="c1", status="error")

        await mw.awrap_tool_call(_make_request("search"), failing)
        blocked = await mw.awrap_tool_call(_make_request("search", call_id="c2"), failing)

        assert "per-run limit" in blocked.content

    def test_the_limit_message_names_the_tool_and_is_flagged_as_a_block(self):
        mw = ToolCallLimitMiddleware({"search": 1})
        mw.wrap_tool_call(_make_request("search"), MagicMock(return_value="ok"))

        blocked = mw.wrap_tool_call(_make_request("search", call_id="c2"), MagicMock())

        assert blocked.name == "search"
        assert blocked.tool_call_id == "c2"
        assert blocked.additional_kwargs == {"abt_tool_call_limit_blocked": True}


class TestThroughAToolNode:
    """Real LangGraph `ToolNode`: one AIMessage carrying parallel calls to the same tool."""

    @staticmethod
    def _agent(tool, *, limit):
        from langchain.agents import create_agent
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration, ChatResult

        class _Model(BaseChatModel):
            replies: list
            calls: int = 0

            @property
            def _llm_type(self) -> str:
                return "scripted"

            def bind_tools(self, tools, **_kw):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **_kw):
                reply = self.replies[min(self.calls, len(self.replies) - 1)]
                self.calls += 1
                return ChatResult(generations=[ChatGeneration(message=reply)])

        parallel = AIMessage(
            content="",
            tool_calls=[{"name": tool.name, "args": {"q": f"q{i}"}, "id": f"c{i}"} for i in range(4)],
        )
        model = _Model(replies=[parallel, AIMessage(content="done")])
        return create_agent(model, tools=[tool], middleware=[ToolCallLimitMiddleware({tool.name: limit})])

    @pytest.mark.asyncio
    async def test_parallel_async_tool_calls_respect_the_limit(self):
        import asyncio

        from langchain_core.messages import HumanMessage, ToolMessage
        from langchain_core.tools import tool

        ran: list[str] = []

        @tool
        async def lookup(q: str) -> str:
            """Look something up."""
            ran.append(q)
            await asyncio.sleep(0.01)
            return f"found {q}"

        result = await self._agent(lookup, limit=2).ainvoke({"messages": [HumanMessage("go")]})

        tool_messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(ran) == 2
        assert [m.status for m in tool_messages].count("error") == 2

    def test_parallel_sync_tool_calls_respect_the_limit(self):
        import threading
        import time

        from langchain_core.messages import HumanMessage, ToolMessage
        from langchain_core.tools import tool

        ran: list[str] = []
        lock = threading.Lock()

        @tool
        def lookup(q: str) -> str:
            """Look something up."""
            with lock:
                ran.append(q)
            time.sleep(0.02)
            return f"found {q}"

        result = self._agent(lookup, limit=1).invoke({"messages": [HumanMessage("go")]})

        tool_messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(ran) == 1
        assert [m.status for m in tool_messages].count("error") == 3


def _call(name: str, call_id: str, **args):
    from langchain_core.messages import AIMessage

    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _scripted_model(replies):
    """A fake chat model replaying *replies* in order (an ``Exception`` entry is raised instead)."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.outputs import ChatGeneration, ChatResult

    class _Model(BaseChatModel):
        script: list
        calls: int = 0

        @property
        def _llm_type(self) -> str:
            return "scripted"

        def bind_tools(self, tools, **_kw):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **_kw):
            reply = self.script[self.calls]
            self.calls += 1
            if isinstance(reply, Exception):
                raise reply
            return ChatResult(generations=[ChatGeneration(message=reply)])

    return _Model(script=replies)


def _scripted_agent(tools, replies, saver, *, limit=1, limited="lookup", outer=()):
    """A real compiled graph whose model replays *replies*."""
    from langchain.agents import create_agent

    return create_agent(
        _scripted_model(replies),
        tools=tools,
        middleware=[*outer, ToolCallLimitMiddleware({limited: limit})],
        checkpointer=saver,
    )


def _tool_statuses(result) -> list[str | None]:
    from langchain_core.messages import ToolMessage

    return [m.status for m in result["messages"] if isinstance(m, ToolMessage)]


def _flaky_tool(ran):
    from langchain_core.tools import tool

    @tool
    def flaky(job: str) -> str:
        """A tool that always fails."""
        ran.append(job)
        raise RuntimeError("upstream is down")

    return flaky


def _tools(ran):
    from langchain_core.tools import tool
    from langgraph.types import interrupt

    @tool
    def lookup(q: str) -> str:
        """Look something up."""
        ran.append(q)
        return f"found {q}"

    @tool
    def ask() -> str:
        """Ask a human for approval."""
        return str(interrupt("approve?"))

    return [lookup, ask]


class TestCountsSurviveAResume:
    """What ran this turn is read back from the turn's messages, so a rebuilt agent (a new process) carries on."""

    def test_a_resumed_run_on_a_rebuilt_agent_keeps_its_count(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        saver, ran = InMemorySaver(), []
        config = {"configurable": {"thread_id": "t1"}}
        paused = _scripted_agent(_tools(ran), [_call("lookup", "a", q="first"), _call("ask", "b")], saver)
        paused.invoke({"messages": [HumanMessage("go")]}, config)
        assert ran == ["first"]

        # A new process: nothing in memory, only the checkpoint.
        rebuilt = _scripted_agent(_tools(ran), [_call("lookup", "c", q="second"), AIMessage(content="done")], saver)
        result = rebuilt.invoke(Command(resume="yes"), config)

        assert ran == ["first"]
        assert _tool_statuses(result) == ["success", "success", "error"]

    def test_a_new_turn_on_the_thread_gets_a_fresh_allowance(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver

        ran: list[str] = []
        config = {"configurable": {"thread_id": "t1"}}
        replies = [
            _call("lookup", "a", q="turn1"),
            AIMessage(content="done 1"),
            _call("lookup", "b", q="turn2"),
            AIMessage(content="done 2"),
        ]
        agent = _scripted_agent(_tools(ran), replies, InMemorySaver())

        agent.invoke({"messages": [HumanMessage("one")]}, config)
        agent.invoke({"messages": [HumanMessage("two")]}, config)

        assert ran == ["turn1", "turn2"]

    def test_a_new_turn_resets_even_for_a_rebuilt_agent(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver

        saver, ran = InMemorySaver(), []
        config = {"configurable": {"thread_id": "t1"}}
        first = _scripted_agent(_tools(ran), [_call("lookup", "a", q="one"), AIMessage(content="x")], saver)
        first.invoke({"messages": [HumanMessage("one")]}, config)

        second = _scripted_agent(_tools(ran), [_call("lookup", "b", q="two"), AIMessage(content="y")], saver)
        result = second.invoke({"messages": [HumanMessage("two")]}, config)

        assert ran == ["one", "two"]
        assert "error" not in _tool_statuses(result)

    def test_a_retry_of_the_same_turn_cannot_refund_calls(self):
        """`run_agent_stream` resubmits the same input after a transient failure."""
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver

        ran: list[str] = []
        config = {"configurable": {"thread_id": "t1"}}
        replies = [
            _call("lookup", "a", q="before-failure"),
            RuntimeError("transient provider failure"),
            _call("lookup", "b", q="after-retry"),
            AIMessage(content="done"),
        ]
        agent = _scripted_agent(_tools(ran), replies, InMemorySaver())
        turn_input = {"messages": [HumanMessage("go")]}

        with pytest.raises(RuntimeError, match="transient"):
            agent.invoke(turn_input, config)
        result = agent.invoke(turn_input, config)

        assert ran == ["before-failure"]
        assert _tool_statuses(result)[-1] == "error"

    def test_a_limited_tool_that_interrupts_gets_its_slot_back(self):
        """The interrupted attempt hasn't finished: the re-run after the resume is the one that counts."""
        from langchain_core.messages import AIMessage, HumanMessage
        from langchain_core.tools import tool
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command, interrupt

        @tool
        def gated(x: str) -> str:
            """A tool that asks for approval itself."""
            return str(interrupt("approve?"))

        saver, config = InMemorySaver(), {"configurable": {"thread_id": "t1"}}
        paused = _scripted_agent([gated], [_call("gated", "a", x="db")], saver, limited="gated")
        paused.invoke({"messages": [HumanMessage("go")]}, config)

        rebuilt = _scripted_agent([gated], [AIMessage(content="done")], saver, limited="gated")
        result = rebuilt.invoke(Command(resume="yes"), config)

        assert _tool_statuses(result) == ["success"]

    def test_a_finished_sibling_is_counted_once_and_not_rerun_when_another_call_interrupts(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        saver, ran = InMemorySaver(), []
        config = {"configurable": {"thread_id": "t1"}}
        parallel = AIMessage(
            content="",
            tool_calls=[
                {"name": "lookup", "args": {"q": "x"}, "id": "l1"},
                {"name": "ask", "args": {}, "id": "a1"},
            ],
        )
        paused = _scripted_agent(_tools(ran), [parallel], saver)
        paused.invoke({"messages": [HumanMessage("go")]}, config)

        rebuilt = _scripted_agent(_tools(ran), [_call("lookup", "l2", q="y"), AIMessage(content="done")], saver)
        result = rebuilt.invoke(Command(resume="yes"), config)

        assert ran == ["x"]
        assert _tool_statuses(result) == ["success", "success", "error"]

    def test_a_resume_works_with_the_real_error_wrapper_outermost(self):
        """abt installs `ToolErrorMiddleware` outside every declared wrapper."""
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        from abt.infra.llm.tool_error_unwrap import build_tool_error_middleware

        saver, ran = InMemorySaver(), []
        config = {"configurable": {"thread_id": "t1"}}
        paused = _scripted_agent(
            _tools(ran),
            [_call("lookup", "a", q="first"), _call("ask", "b")],
            saver,
            outer=[build_tool_error_middleware()],
        )
        paused.invoke({"messages": [HumanMessage("go")]}, config)

        rebuilt = _scripted_agent(
            _tools(ran),
            [_call("lookup", "c", q="second"), AIMessage(content="done")],
            saver,
            outer=[build_tool_error_middleware()],
        )
        result = rebuilt.invoke(Command(resume="yes"), config)

        assert ran == ["first"]
        assert _tool_statuses(result) == ["success", "success", "error"]

    def test_a_tool_returning_its_own_command_is_counted(self):
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from langchain_core.tools import tool
        from langgraph.checkpoint.memory import InMemorySaver

        @tool
        def mark(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
            """Return a Command that adds a ToolMessage."""
            return Command(update={"messages": [ToolMessage("marked", tool_call_id=tool_call_id)]})

        agent = _scripted_agent(
            [mark],
            [_call("mark", "a"), _call("mark", "b"), AIMessage(content="done")],
            InMemorySaver(),
            limited="mark",
        )

        result = agent.invoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}})

        assert next(m.content for m in result["messages"] if isinstance(m, ToolMessage)) == "marked"
        assert _tool_statuses(result) == ["success", "error"]


class TestFailedCallsCount:
    """A call that raised used its slot, through the real stack and across a resume."""

    def test_an_always_raising_tool_is_capped_in_a_real_graph(self):
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from langgraph.checkpoint.memory import InMemorySaver

        from abt.infra.llm.tool_error_unwrap import build_tool_error_middleware

        ran: list[str] = []
        replies = [
            _call("flaky", "a", job="1"),
            _call("flaky", "b", job="2"),
            _call("flaky", "c", job="3"),
            AIMessage(content="done"),
        ]
        agent = _scripted_agent(
            [_flaky_tool(ran)], replies, InMemorySaver(), limited="flaky", outer=[build_tool_error_middleware()]
        )

        result = agent.invoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}})

        tool_messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert ran == ["1"]
        assert tool_messages[0].content.startswith("Tool failed")
        assert all("per-run limit" in m.content for m in tool_messages[1:])
        assert [m.name for m in tool_messages] == ["flaky", "flaky", "flaky"]

    def test_a_failed_call_stays_counted_after_a_resume(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        from abt.infra.llm.tool_error_unwrap import build_tool_error_middleware

        saver, ran = InMemorySaver(), []
        config = {"configurable": {"thread_id": "t1"}}
        tools = [_flaky_tool(ran), *_tools([])[1:]]
        outer = [build_tool_error_middleware()]
        paused = _scripted_agent(
            tools, [_call("flaky", "a", job="1"), _call("ask", "b")], saver, limited="flaky", outer=outer
        )
        paused.invoke({"messages": [HumanMessage("go")]}, config)

        rebuilt = _scripted_agent(
            tools, [_call("flaky", "c", job="2"), AIMessage(content="done")], saver, limited="flaky", outer=outer
        )
        result = rebuilt.invoke(Command(resume="yes"), config)

        assert ran == ["1"]
        assert _tool_statuses(result) == ["error", "success", "error"]

    @pytest.mark.parametrize("retry_is_outer", [True, False], ids=["retry-outside-limit", "retry-inside-limit"])
    def test_tool_retry_re_runs_one_call_without_using_extra_slots(self, retry_is_outer):
        """Works wherever `tool_retry` sits: a retry shares the slot of the call it retries."""
        from langchain.agents import create_agent
        from langchain.agents.middleware import ToolRetryMiddleware
        from langchain_core.messages import AIMessage, HumanMessage
        from langchain_core.tools import tool
        from langgraph.checkpoint.memory import InMemorySaver

        from abt.infra.llm.tool_error_unwrap import build_tool_error_middleware

        attempts: list[str] = []

        @tool
        def unstable(job: str) -> str:
            """Fails twice, then works."""
            attempts.append(job)
            if len(attempts) < 3:
                raise RuntimeError("transient")
            return f"done {job}"

        retry = ToolRetryMiddleware(
            max_retries=2, initial_delay=0.0, backoff_factor=0.0, jitter=False, on_failure="error"
        )
        limit = ToolCallLimitMiddleware({"unstable": 1})
        wrappers = [retry, limit] if retry_is_outer else [limit, retry]
        agent = create_agent(
            _scripted_model(
                [
                    _call("unstable", "a", job="first"),
                    _call("unstable", "b", job="second"),
                    AIMessage(content="done"),
                ]
            ),
            tools=[unstable],
            middleware=[build_tool_error_middleware(), *wrappers],
            checkpointer=InMemorySaver(),
        )

        result = agent.invoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}})

        assert attempts == ["first", "first", "first"]
        statuses = _tool_statuses(result)
        assert statuses == ["success", "error"]


class TestProvidersThatReuseCallIds:
    def test_a_limit_above_one_is_reached_exactly_when_ids_restart_every_step(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver

        ran: list[str] = []
        replies = [
            _call("lookup", "0", q="one"),
            _call("lookup", "0", q="two"),
            _call("lookup", "0", q="three"),
            _call("lookup", "0", q="four"),
            AIMessage(content="done"),
        ]
        agent = _scripted_agent(_tools(ran), replies, InMemorySaver(), limit=3)

        result = agent.invoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}})

        assert ran == ["one", "two", "three"]
        assert _tool_statuses(result) == ["success", "success", "success", "error"]

    def test_the_count_survives_a_resume_when_ids_restart_every_step(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        saver, ran = InMemorySaver(), []
        config = {"configurable": {"thread_id": "t1"}}
        paused = _scripted_agent(_tools(ran), [_call("lookup", "0", q="one"), _call("ask", "0")], saver, limit=2)
        paused.invoke({"messages": [HumanMessage("go")]}, config)

        rebuilt = _scripted_agent(
            _tools(ran),
            [_call("lookup", "0", q="two"), _call("lookup", "0", q="three"), AIMessage(content="done")],
            saver,
            limit=2,
        )
        rebuilt.invoke(Command(resume="yes"), config)

        assert ran == ["one", "two"]


class TestUsedThisTurn:
    """The count read back from the turn's own messages."""

    @staticmethod
    def _calls(*calls):
        return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id} for name, call_id in calls])

    @staticmethod
    def _human(call_id):
        from langchain_core.messages import HumanMessage

        return HumanMessage("go", id=call_id)

    @staticmethod
    def _state(*messages, turn_id="h1"):
        return {"messages": list(messages), "tool_call_limit_turn_id": turn_id}

    def test_counts_the_calls_of_that_tool_that_got_a_result(self):
        from langchain_core.messages import ToolMessage

        state = self._state(
            self._human("h1"),
            self._calls(("search", "a"), ("grep", "b")),
            ToolMessage("r", tool_call_id="a"),
            ToolMessage("r", tool_call_id="b"),
        )

        assert _used_this_turn(state, "search") == 1
        assert _used_this_turn(state, "grep") == 1
        assert _used_this_turn(state, "other") == 0

    def test_call_ids_reused_by_every_response_do_not_inflate_the_count(self):
        """Some providers restart call ids at 0 on each response: a pending call is not an answered one."""
        from langchain_core.messages import ToolMessage

        state = self._state(
            self._human("h1"),
            self._calls(("search", "0")),
            ToolMessage("r", tool_call_id="0"),
            self._calls(("search", "0")),
            ToolMessage("r", tool_call_id="0"),
            self._calls(("search", "0")),
        )

        assert _used_this_turn(state, "search") == 2

    def test_a_duplicate_result_for_one_call_counts_once(self):
        from langchain_core.messages import ToolMessage

        state = self._state(
            self._human("h1"),
            self._calls(("search", "a")),
            ToolMessage("r", tool_call_id="a"),
            ToolMessage("r again", tool_call_id="a"),
        )

        assert _used_this_turn(state, "search") == 1

    def test_a_call_without_a_result_yet_does_not_count(self):
        """In flight, or interrupted: it counts once it has a result."""
        state = self._state(self._human("h1"), self._calls(("search", "a")))

        assert _used_this_turn(state, "search") == 0

    def test_a_cache_hit_does_not_count(self):
        from langchain_core.messages import ToolMessage

        from abt.infra.llm.tool_result_cache import CACHE_HIT_MARKER

        state = self._state(
            self._human("h1"),
            self._calls(("search", "a")),
            ToolMessage(f"{CACHE_HIT_MARKER}\nold", tool_call_id="a"),
        )

        assert _used_this_turn(state, "search") == 0

    def test_a_call_the_limit_blocked_does_not_count(self):
        from langchain_core.messages import ToolMessage

        state = self._state(
            self._human("h1"),
            self._calls(("search", "a")),
            ToolMessage("blocked", tool_call_id="a", additional_kwargs={"abt_tool_call_limit_blocked": True}),
        )

        assert _used_this_turn(state, "search") == 0

    def test_earlier_turns_of_the_thread_do_not_count(self):
        from langchain_core.messages import ToolMessage

        state = self._state(
            self._human("h0"),
            self._calls(("search", "old")),
            ToolMessage("r", tool_call_id="old"),
            self._human("h1"),
            self._calls(("search", "new")),
            ToolMessage("r", tool_call_id="new"),
        )

        assert _used_this_turn(state, "search") == 1

    @pytest.mark.parametrize("turn_id", [None, "gone"])
    def test_without_the_turns_input_in_the_history_nothing_is_read_back(self, turn_id):
        """Fails open: better to under-count than to block work that should run."""
        from langchain_core.messages import ToolMessage

        state = self._state(
            self._human("h1"), self._calls(("search", "a")), ToolMessage("r", tool_call_id="a"), turn_id=turn_id
        )

        assert _used_this_turn(state, "search") == 0

    def test_a_fresh_instance_honours_what_the_state_says_already_ran(self):
        from langchain_core.messages import ToolMessage

        mw = ToolCallLimitMiddleware({"search": 1})
        req = _make_request("search", call_id="c9")
        req.state = self._state(self._human("h1"), self._calls(("search", "a")), ToolMessage("r", tool_call_id="a"))
        handler = MagicMock(return_value="ok")

        result = mw.wrap_tool_call(req, handler)

        assert handler.call_count == 0
        assert result.status == "error"

    def test_state_and_in_memory_claims_are_not_added_together(self):
        """A finished call is in both; adding them would block a call one slot too early."""
        from langchain_core.messages import ToolMessage

        mw = ToolCallLimitMiddleware({"search": 3})
        handler = MagicMock(return_value="ok")
        req = _make_request("search")
        req.state = self._state(self._human("h1"), self._calls(("search", "a")), ToolMessage("r", tool_call_id="a"))
        mw._slots_for(None).counts["search"] = 1  # the same finished call, already claimed in this process

        for i in range(2):
            req.tool_call["id"] = f"n{i}"
            assert mw.wrap_tool_call(req, handler) == "ok"

        assert handler.call_count == 2

    def test_a_request_without_state_is_counted_in_memory_only(self):
        mw = ToolCallLimitMiddleware({"search": 1})
        handler = MagicMock(return_value="ok")

        assert mw.wrap_tool_call(_make_request("search"), handler) == "ok"
        assert mw.wrap_tool_call(_make_request("search", call_id="c2"), handler).status == "error"


class TestBeforeAgent:
    @staticmethod
    def _state(turn_id, *, recorded=None):
        from langchain_core.messages import HumanMessage

        return {
            "messages": [HumanMessage("go", id=turn_id)] if turn_id else [HumanMessage("go")],
            "tool_call_limit_turn_id": recorded,
        }

    def test_a_new_turn_records_its_id_and_clears_the_in_memory_state(self):
        mw = ToolCallLimitMiddleware({"search": 3})
        slots = mw._slots_for("h2")
        slots.counts["search"] = 2
        slots.raised.add("c1")

        update = mw.before_agent(self._state("h2", recorded="h1"), None)

        assert update == {"tool_call_limit_turn_id": "h2"}
        assert mw._slots_for("h2").counts["search"] == 0
        assert mw._slots_for("h2").raised == set()

    def test_the_same_turn_resubmitted_keeps_everything(self):
        mw = ToolCallLimitMiddleware({"search": 3})
        slots = mw._slots_for("h1")
        slots.counts["search"] = 2
        slots.raised.add("c1")

        assert mw.before_agent(self._state("h1", recorded="h1"), None) is None
        assert mw._slots_for("h1").counts["search"] == 2
        assert mw._slots_for("h1").raised == {"c1"}

    def test_a_new_turn_leaves_the_claims_of_a_concurrent_turn_alone(self):
        mw = ToolCallLimitMiddleware({"search": 3})
        mw._slots_for("h1").counts["search"] = 2

        mw.before_agent(self._state("h2"), None)

        assert mw._slots_for("h1").counts["search"] == 2
        assert mw._slots_for("h2").counts["search"] == 0

    def test_a_first_turn_only_records_its_id(self):
        mw = ToolCallLimitMiddleware({"search": 3})

        assert mw.before_agent(self._state("h1"), None) == {"tool_call_limit_turn_id": "h1"}

    def test_input_without_an_id_is_a_new_turn_with_a_key_of_its_own_every_time(self):
        mw = ToolCallLimitMiddleware({"search": 3})

        first = mw.before_agent(self._state(None, recorded=None), None)["tool_call_limit_turn_id"]
        mw._slots_for(first).counts["search"] = 2
        second = mw.before_agent(self._state(None, recorded=None), None)["tool_call_limit_turn_id"]

        assert first and second and first != second
        assert mw._slots_for(first).counts["search"] == 2, "a concurrent id-less invocation keeps its claims"
        assert mw._slots_for(second).counts["search"] == 0

    def test_concurrent_turns_each_get_exactly_their_own_limit(self):
        import threading

        from langchain_core.messages import HumanMessage

        mw = ToolCallLimitMiddleware({"search": 3})
        threads_n = 16
        barrier = threading.Barrier(threads_n)
        ran: list[int] = [0] * threads_n

        def invocation(n: int) -> None:
            state = {"messages": [HumanMessage("go", id=f"h{n}")]}
            barrier.wait()
            state.update(mw.before_agent(state, None) or {})
            for i in range(6):
                req = _make_request("search", call_id=f"{n}-{i}")
                req.state = state
                if mw.wrap_tool_call(req, lambda r: "ok") == "ok":
                    ran[n] += 1

        workers = [threading.Thread(target=invocation, args=(n,)) for n in range(threads_n)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()

        assert ran == [3] * threads_n

    def test_the_slot_table_drops_the_least_recently_used_turn(self, monkeypatch):
        monkeypatch.setattr("abt.infra.llm.tool_call_limit._MAX_TRACKED_TURNS", 3)
        mw = ToolCallLimitMiddleware({"search": 3})
        for key in ("a", "b", "c"):
            mw._slots_for(key).counts["search"] = 1

        mw._slots_for("a")  # a running turn's tool call refreshes it
        mw._slots_for("d")

        assert list(mw._slots) == ["c", "a", "d"]
        assert mw._slots_for("a").counts["search"] == 1, "the turn in use kept its claims"

    @pytest.mark.asyncio
    async def test_async_hook_matches_the_sync_one(self):
        mw = ToolCallLimitMiddleware({"search": 3})

        assert await mw.abefore_agent(self._state("h2", recorded="h1"), None) == {"tool_call_limit_turn_id": "h2"}


class TestInFlightClaimsSurviveEviction:
    def test_a_call_in_flight_keeps_its_turn_when_the_table_fills(self, monkeypatch):
        from langchain_core.messages import HumanMessage

        monkeypatch.setattr("abt.infra.llm.tool_call_limit._MAX_TRACKED_TURNS", 2)
        mw = ToolCallLimitMiddleware({"search": 1})
        state = {"messages": [HumanMessage("go", id="h1")]}
        state.update(mw.before_agent(state, None) or {})
        second_call: list[Any] = []

        def first_call(_req: Any) -> str:
            for other in ("h2", "h3", "h4"):  # other turns refresh the table while this call runs
                mw._slots_for(other)
            second = _make_request("search", call_id="c2")
            second.state = state
            second_call.append(mw.wrap_tool_call(second, lambda r: "ran"))
            return "ok"

        first = _make_request("search", call_id="c1")
        first.state = state
        assert mw.wrap_tool_call(first, first_call) == "ok"

        assert second_call[0].status == "error", "the limit of one held while the first call was still running"
