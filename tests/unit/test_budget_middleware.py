"""Tests for TokenBudgetMiddleware."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult

from abt.infra.llm.constants import ABT_RUN_WARNING_BUDGET, ABT_RUN_WARNING_KEY
from abt.infra.llm.run_stop import stop_from_message
from abt.infra.llm.token_budget_middleware import (
    AbtModelCallLimitMiddleware,
    TokenBudgetMiddleware,
)


def _make_ai_message(input_tokens: int, output_tokens: int) -> SimpleNamespace:
    return SimpleNamespace(
        type="ai",
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    )


def _make_state(messages: list[Any]) -> dict:
    return {"messages": messages}


def _dummy_runtime() -> None:
    return None


# ── TokenBudgetMiddleware ────────────────────────────────────────────────────


def test_token_budget_middleware_rejects_zero_limit() -> None:
    with pytest.raises(ValueError, match="max_total_tokens"):
        TokenBudgetMiddleware(max_total_tokens=0)


def test_token_budget_middleware_emits_delta_under_limit() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=1000)
    state = _make_state([_make_ai_message(100, 50)])
    result = mw.after_model(state, _dummy_runtime())
    assert result is not None
    assert "jump_to" not in result
    assert result["_abt_total_tokens"] == 150


def test_token_budget_middleware_jumps_to_end_when_exceeded() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=100)
    state = _make_state([_make_ai_message(80, 50)])  # 130 > 100
    result = mw.after_model(state, _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    msgs = result.get("messages", [])
    assert len(msgs) == 1
    marker = msgs[0].additional_kwargs.get(ABT_RUN_WARNING_KEY)
    assert marker == ABT_RUN_WARNING_BUDGET


def test_token_budget_middleware_exactly_at_limit_triggers() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=150)
    state = _make_state([_make_ai_message(100, 50)])  # 150 >= 150
    result = mw.after_model(state, _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"


def test_token_budget_middleware_accumulates_across_calls() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=500)
    # Call 1: 150 tokens (under budget)
    state1 = {"messages": [_make_ai_message(100, 50)], "_abt_total_tokens": 0}
    r1 = mw.after_model(state1, _dummy_runtime())
    assert r1 is not None
    assert "jump_to" not in r1
    # Call 2: 280 tokens accumulated (under budget)
    state2 = {"messages": [_make_ai_message(100, 50), _make_ai_message(200, 80)], "_abt_total_tokens": 150}
    r2 = mw.after_model(state2, _dummy_runtime())
    assert "jump_to" not in r2
    # Call 3: 610 tokens accumulated (over budget)
    state3 = {
        "messages": [_make_ai_message(100, 50), _make_ai_message(200, 80), _make_ai_message(100, 80)],
        "_abt_total_tokens": 430,
    }
    r3 = mw.after_model(state3, _dummy_runtime())
    assert r3 is not None
    assert r3.get("jump_to") == "end"


def test_token_budget_state_survives_compaction() -> None:
    """State-native _abt_total_tokens survives compaction (graph-level field, not message-bound)."""
    mw = TokenBudgetMiddleware(max_total_tokens=500)
    # Step 1: 400 tokens accumulated in state
    state1 = {"messages": [_make_ai_message(60, 50)], "_abt_total_tokens": 400}
    result1 = mw.after_model(state1, _dummy_runtime())
    # 400 + 110 (last delta) = 510 > 500 → triggers budget exit
    assert result1 is not None
    assert result1.get("jump_to") == "end"

    # Step 2: under budget — compaction replaced old messages but state field preserved
    mw2 = TokenBudgetMiddleware(max_total_tokens=500)
    compacted_state = {"messages": [_make_ai_message(30, 20)], "_abt_total_tokens": 300}
    result2 = mw2.after_model(compacted_state, _dummy_runtime())
    # 300 + 50 = 350 < 500 → no exit
    assert result2 is not None
    assert "jump_to" not in result2
    assert result2["_abt_total_tokens"] == 50


@pytest.mark.asyncio
async def test_token_budget_middleware_async_mirrors_sync() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=100)
    state = _make_state([_make_ai_message(80, 50)])
    sync_result = mw.after_model(state, _dummy_runtime())
    async_result = await mw.aafter_model(state, _dummy_runtime())
    assert sync_result == async_result


# ── Integration: budget_exhausted via stream marker ───────────────────────────


# ── Subagent token roll-up ────────────────────────────────────────────────────


def _fake_get_config(credits: dict[str, int], *, owner: bool = True) -> object:
    """Return a callable that simulates langgraph.config.get_config() with credits."""
    return lambda: {
        "configurable": {
            "_abt_subagent_credits": credits,
            "_abt_subagent_credits_owner": owner,
        }
    }


def test_subagent_credits_ignored_when_not_owner() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=400)
    state = {"messages": [_make_ai_message(200, 100)], "_abt_total_tokens": 0}
    credits = {"total": 200}

    import abt.infra.llm.token_budget_middleware as _tbm

    with patch.object(_tbm, "_lg_get_config", _fake_get_config(credits, owner=False)):
        result = mw.after_model(state, _dummy_runtime())

    # Not owner → credits ignored, total = 0 + 300 + 0 = 300 < 400
    assert result is not None
    assert "jump_to" not in result
    assert result["_abt_total_tokens"] == 300


def test_subagent_credits_add_to_state_total() -> None:
    """Subagent credits injected via configurable are added to the state total."""
    mw = TokenBudgetMiddleware(max_total_tokens=600)
    # Parent messages account for 300 tokens; subagent used another 200 → total = 500.
    state = {"messages": [_make_ai_message(200, 100)], "_abt_total_tokens": 0}
    credits = {"total": 200}  # 200 subagent tokens (combined in+out delta)

    import abt.infra.llm.token_budget_middleware as _tbm

    with patch.object(_tbm, "_lg_get_config", _fake_get_config(credits)):
        result = mw.after_model(state, _dummy_runtime())

    # 0 + 300 (delta) + 200 (credits) = 500 < 600 → under budget
    assert result is not None
    assert "jump_to" not in result
    assert result["_abt_total_tokens"] == 300


def test_compaction_then_subagent_credits_adds_on_top_of_state_total() -> None:
    """Subagent credits added on top of accumulated _abt_total_tokens push over budget."""
    mw = TokenBudgetMiddleware(max_total_tokens=500)
    # Call 1: 400 tokens accumulated in state
    state1 = {"messages": [_make_ai_message(200, 200)], "_abt_total_tokens": 0}
    mw.after_model(state1, _dummy_runtime())

    # Call 2: compacted messages, state carries 400 from reducer, delta = 20
    compacted = SimpleNamespace(type="human", content="summary")
    state2 = {"messages": [compacted, _make_ai_message(10, 10)], "_abt_total_tokens": 400}
    mw.after_model(state2, _dummy_runtime())

    # Call 3: subagent credits push over budget (420 + 20 + 150 = 590 >= 500)
    import abt.infra.llm.token_budget_middleware as _tbm

    state3 = {"messages": [compacted, _make_ai_message(10, 10)], "_abt_total_tokens": 420}
    with patch.object(_tbm, "_lg_get_config", _fake_get_config({"total": 150})):
        result = mw.after_model(state3, _dummy_runtime())

    assert result is not None
    assert result.get("jump_to") == "end"


def test_subagent_usage_marker_pushes_over_budget_triggers_exit() -> None:
    """Credits from subagent runs that push the total above the budget trigger wrap-up."""
    mw = TokenBudgetMiddleware(max_total_tokens=400)
    state = {"messages": [_make_ai_message(200, 100)], "_abt_total_tokens": 0}
    credits = {"total": 150}  # subagent added 150 → 0 + 300 + 150 = 450 > 400

    import abt.infra.llm.token_budget_middleware as _tbm

    with patch.object(_tbm, "_lg_get_config", _fake_get_config(credits)):
        result = mw.after_model(state, _dummy_runtime())

    assert result is not None
    assert result.get("jump_to") == "end"
    msgs = result.get("messages", [])
    assert msgs[0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_BUDGET


def test_abt_model_call_limit_middleware_tags_limit_exit() -> None:
    mw = AbtModelCallLimitMiddleware(run_limit=1, exit_behavior="end")
    # Simulate state where the next model call would exceed run_limit (count already at limit).
    state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}
    result = mw.before_model(state, _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    msg = result["messages"][0]
    assert msg.additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_BUDGET
    # The stock limit sentence is a diagnostic, not an answer: it rides in the typed stop only.
    assert msg.content == ""
    assert stop_from_message(msg).reason.startswith("Model call limits exceeded")


def test_abt_model_call_limit_middleware_grace_turn_nudges_before_ending() -> None:
    """With grace_turn=True, the first limit hit nudges (no jump_to) instead of ending —
    regression for the bug where a hard limit discarded the whole subagent run with
    output: null, forcing a full duplicate re-dispatch."""
    mw = AbtModelCallLimitMiddleware(
        run_limit=1,
        exit_behavior="end",
        grace_turn=True,
        output_schema_tool_name="SubAgentResponse",
    )
    state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}

    first = mw.before_model(state, _dummy_runtime())
    assert first is not None
    assert "jump_to" not in first
    nudge = first["messages"][0]
    assert "SubAgentResponse" in nudge.content
    assert "wrap up" in nudge.content.lower()
    assert first["_abt_grace_used"] is True

    # The model took its real turn; the grace flag it wrote is threaded through state
    # (as LangGraph would do), not read back off the middleware instance — regression
    # where a ContextVar-backed flag never survived to this second call.
    state = {**state, **first}
    second = mw.before_model(state, _dummy_runtime())
    assert second is not None
    assert second.get("jump_to") == "end"
    msg = second["messages"][0]
    assert msg.additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_BUDGET


def test_abt_model_call_limit_middleware_grace_turn_disabled_by_default() -> None:
    """grace_turn defaults to False — omitting it keeps today's immediate-exit behavior."""
    mw = AbtModelCallLimitMiddleware(run_limit=1, exit_behavior="end")
    state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}
    result = mw.before_model(state, _dummy_runtime())
    assert result.get("jump_to") == "end"


def test_abt_model_call_limit_middleware_grace_turn_resets_per_dispatch() -> None:
    """A fresh dispatch of a reused subagent middleware instance starts from a fresh
    state dict (no `_abt_grace_used` key carried over), so it gets its own grace turn —
    no explicit reset hook needed, unlike the checkpointed-state fields on
    RunTimeoutMiddleware/LoopDetectionMiddleware."""
    mw = AbtModelCallLimitMiddleware(run_limit=1, exit_behavior="end", grace_turn=True)

    first_run_state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}
    first_run_nudge = mw.before_model(first_run_state, _dummy_runtime())
    assert "jump_to" not in first_run_nudge

    second_run_state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}
    second_run_nudge = mw.before_model(second_run_state, _dummy_runtime())
    assert "jump_to" not in second_run_nudge


@pytest.mark.asyncio
async def test_run_agent_stream_model_call_limit_marker_sets_warning() -> None:
    """Model-call limit exit must surface as budget_exhausted via abt_run_warning."""
    from types import SimpleNamespace

    from langchain_core.messages import AIMessageChunk

    from abt.core.components.stream_processor import run_agent_stream
    from abt.infra.llm.logging_callback import TokenAuditCallback
    from abt.output.sink import NullRunOutputSink

    marker = AIMessageChunk(
        content="Model call limits exceeded: run limit (3/3)",
        additional_kwargs={ABT_RUN_WARNING_KEY: ABT_RUN_WARNING_BUDGET},
    )

    async def astream(*_a, **_kw):
        yield {"type": "messages", "data": (marker, {}), "ns": []}

    agent = SimpleNamespace(astream=astream)
    out = await run_agent_stream(
        agent=agent,
        initial_messages=[],
        skill_files={},
        sink=NullRunOutputSink(),
        thread_id="test-mcl",
        stream_callbacks=[TokenAuditCallback()],
    )
    assert out.run_warning == "budget_exhausted"


@pytest.mark.asyncio
async def test_run_agent_stream_token_budget_middleware_marker_sets_warning() -> None:
    """End-to-end: a budget-exhausted marker from TokenBudgetMiddleware produces run_warning."""
    from types import SimpleNamespace

    from langchain_core.messages import AIMessageChunk

    from abt.core.components.stream_processor import run_agent_stream
    from abt.infra.llm.logging_callback import TokenAuditCallback
    from abt.output.sink import NullRunOutputSink

    marker = AIMessageChunk(
        content="Token budget exhausted.",
        additional_kwargs={ABT_RUN_WARNING_KEY: ABT_RUN_WARNING_BUDGET},
    )

    async def astream(*_a, **_kw):
        yield {"type": "messages", "data": (marker, {}), "ns": []}

    agent = SimpleNamespace(astream=astream)
    out = await run_agent_stream(
        agent=agent,
        initial_messages=[],
        skill_files={},
        sink=NullRunOutputSink(),
        thread_id="test-budget",
        stream_callbacks=[TokenAuditCallback()],
    )
    assert out.run_warning == "budget_exhausted"
    assert out.recursion_limited is False


class _ScriptedModel(BaseChatModel):
    """Replays *replies* in order; an ``Exception`` entry is raised instead (a transient provider failure)."""

    replies: list[Any]
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **_kw: Any) -> _ScriptedModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **_kw: Any) -> ChatResult:
        reply = self.replies[self.calls]
        self.calls += 1
        if isinstance(reply, Exception):
            raise reply
        return ChatResult(generations=[ChatGeneration(message=reply)])


# ── per-run scope on a checkpointed thread ────────────────────────────────────


def _turn_state(turn_id: str, **extra: Any) -> dict[str, Any]:
    from langchain_core.messages import HumanMessage

    return {"messages": [HumanMessage("go", id=turn_id)], **extra}


def test_before_agent_zeroes_tokens_carried_from_earlier_turns() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=1000)
    state = _turn_state("h2", _abt_total_tokens=900, token_budget_turn_id="h1")
    assert mw.before_agent(state, None) == {"token_budget_turn_id": "h2", "_abt_total_tokens": -900}


def test_before_agent_only_records_the_turn_on_a_fresh_thread() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=1000)
    assert mw.before_agent(_turn_state("h1"), None) == {"token_budget_turn_id": "h1"}


def test_before_agent_keeps_tokens_when_the_same_turn_is_resubmitted() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=1000)
    state = _turn_state("h1", _abt_total_tokens=800, token_budget_turn_id="h1")
    assert mw.before_agent(state, None) is None


def test_before_agent_resets_every_entry_when_the_input_has_no_id() -> None:
    """No stable turn id means a retry can't be told from a new turn: err towards the fresh budget."""
    from langchain_core.messages import HumanMessage

    mw = TokenBudgetMiddleware(max_total_tokens=1000)
    # Explicit ``id=None``: a message built without one is auto-assigned an id, but one restored from an older
    # checkpoint still has none.
    state = {"messages": [HumanMessage("go", id=None)], "_abt_total_tokens": 900, "token_budget_turn_id": None}
    assert mw.before_agent(state, None) == {"token_budget_turn_id": None, "_abt_total_tokens": -900}


def test_before_agent_keeps_tokens_for_thread_scope() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=1000, scope="thread")
    assert mw.before_agent(_turn_state("h2", _abt_total_tokens=900, token_budget_turn_id="h1"), None) is None


@pytest.mark.asyncio
async def test_abefore_agent_matches_before_agent() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=1000)
    state = _turn_state("h2", _abt_total_tokens=900, token_budget_turn_id="h1")
    assert await mw.abefore_agent(state, None) == {"token_budget_turn_id": "h2", "_abt_total_tokens": -900}


def _warnings_over_turns(scope: str, turns: int) -> list[str | None]:
    """Run *turns* turns (500 tokens each) on one checkpointed thread; return each turn's run warning."""
    from itertools import count

    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from abt.runtime.state import AbtAgentState

    usage = {"input_tokens": 400, "output_tokens": 100, "total_tokens": 500}
    replies = (AIMessage(content=f"reply {i}", usage_metadata=usage) for i in count())
    agent = create_agent(
        GenericFakeChatModel(messages=replies),
        tools=[],
        state_schema=AbtAgentState,
        middleware=[TokenBudgetMiddleware(max_total_tokens=1200, scope=scope)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "t1"}}
    out: list[str | None] = []
    for turn in range(turns):
        result = agent.invoke({"messages": [HumanMessage(f"turn {turn}")]}, config)
        out.append(result["messages"][-1].additional_kwargs.get(ABT_RUN_WARNING_KEY))
    return out


def test_every_turn_on_a_thread_gets_the_full_budget() -> None:
    assert _warnings_over_turns("run", turns=5) == [None] * 5


def test_thread_scope_caps_the_whole_conversation() -> None:
    assert _warnings_over_turns("thread", turns=4) == [None, None, ABT_RUN_WARNING_BUDGET, ABT_RUN_WARNING_BUDGET]


def test_a_run_resumed_after_an_interrupt_keeps_its_total() -> None:
    """`before_agent` must not fire on `Command(resume=...)`: the paused run is still the same run."""
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from abt.runtime.state import AbtAgentState

    @tool
    def ask() -> str:
        """Ask the user for approval."""
        return str(interrupt("approve?"))

    usage = {"input_tokens": 400, "output_tokens": 100, "total_tokens": 500}
    replies = [
        AIMessage(content="", tool_calls=[{"name": "ask", "args": {}, "id": "c1"}], usage_metadata=usage),
        AIMessage(content="done", usage_metadata=usage),
    ]
    agent = create_agent(
        _ScriptedModel(replies=replies),
        tools=[ask],
        state_schema=AbtAgentState,
        middleware=[TokenBudgetMiddleware(max_total_tokens=10_000)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "t1"}}

    agent.invoke({"messages": [HumanMessage("go")]}, config)
    assert agent.get_state(config).values["_abt_total_tokens"] == 500

    agent.invoke(Command(resume="yes"), config)
    assert agent.get_state(config).values["_abt_total_tokens"] == 1000


def test_a_retry_of_the_same_turn_keeps_the_tokens_already_spent() -> None:
    """`run_agent_stream` retries a transient failure by resubmitting the same input on the same thread."""
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import InMemorySaver

    from abt.runtime.state import AbtAgentState

    @tool
    def lookup() -> str:
        """Look something up."""
        return "found"

    usage = {"input_tokens": 700, "output_tokens": 100, "total_tokens": 800}
    model = _ScriptedModel(
        replies=[
            AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "c1"}], usage_metadata=usage),
            RuntimeError("transient provider failure"),
            AIMessage(content="done", usage_metadata=usage),
        ]
    )
    agent = create_agent(
        model,
        tools=[lookup],
        state_schema=AbtAgentState,
        middleware=[TokenBudgetMiddleware(max_total_tokens=1000)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "t1"}}
    turn_input = {"messages": [HumanMessage("go")]}

    with pytest.raises(RuntimeError, match="transient"):
        agent.invoke(turn_input, config)
    result = agent.invoke(turn_input, config)

    # 800 tokens were spent before the failure, and 800 more on the retry: 1600 > 1000.
    assert result["messages"][-1].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_BUDGET
