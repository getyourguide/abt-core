"""Tests for adaptive progress tracking middleware."""

from __future__ import annotations

import dataclasses

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from abt.infra.llm.constants import ABT_RUN_WARNING_KEY
from abt.infra.llm.progress_tracker import (
    _MIN_OUTPUT_CHARS,
    ABT_RUN_WARNING_STAGNATION,
    ProgressTrackerMiddleware,
    ProgressTrackerSettings,
)


def _useful_msg() -> AIMessage:
    return AIMessage(content="x" * (_MIN_OUTPUT_CHARS + 1))


def _tool_call_msg() -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "read_file", "args": {}, "id": "x"}])


def _useless_msg() -> AIMessage:
    return AIMessage(content="hmm")


class TestProgressTrackerSettings:
    def test_defaults(self) -> None:
        s = ProgressTrackerSettings()
        assert s.enabled is True
        assert s.warmup_calls == 10
        assert s.check_interval == 5
        assert s.min_progress_rate == 0.3

    def test_frozen(self) -> None:
        s = ProgressTrackerSettings()
        with pytest.raises(dataclasses.FrozenInstanceError):
            s.enabled = False  # type: ignore[misc]

    def test_check_interval_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="check_interval must be >= 1"):
            ProgressTrackerSettings(check_interval=0)

    def test_warmup_calls_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="warmup_calls must be >= 1"):
            ProgressTrackerSettings(warmup_calls=0)


class TestProgressTrackerMiddleware:
    def test_no_action_during_warmup(self) -> None:
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings(warmup_calls=5))
        # 4 AI messages in state → below warmup threshold
        state = {"messages": [_useless_msg() for _ in range(4)]}
        result = mw.after_model(state, None)
        assert result is None

    def test_no_action_when_progress_good(self) -> None:
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings(warmup_calls=5, check_interval=5, min_progress_rate=0.3))
        # 5 useful AI messages → rate=1.0, no stagnation
        state = {"messages": [_useful_msg() for _ in range(5)]}
        result = mw.after_model(state, None)
        assert result is None

    def test_stagnation_triggers_at_check_interval(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=5, check_interval=5, min_progress_rate=0.5)
        mw = ProgressTrackerMiddleware(settings)
        # 10 AI messages: 2 useful + 8 useless → rate=0.2 < 0.5
        msgs = [_useful_msg(), _useful_msg()] + [_useless_msg() for _ in range(8)]
        state = {"messages": msgs}
        result = mw.after_model(state, None)

        assert result is not None
        assert result["jump_to"] == "end"
        assert ABT_RUN_WARNING_KEY in result["messages"][0].additional_kwargs
        assert result["messages"][0].additional_kwargs[ABT_RUN_WARNING_KEY] == ABT_RUN_WARNING_STAGNATION

    def test_no_trigger_between_intervals(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=3, check_interval=5, min_progress_rate=0.5)
        mw = ProgressTrackerMiddleware(settings)
        # 4 AI messages (past warmup=3 but 4%5!=0) → no check
        state = {"messages": [_useless_msg() for _ in range(4)]}
        result = mw.after_model(state, None)
        assert result is None

    def test_tool_calls_count_as_useful(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=5, check_interval=5, min_progress_rate=0.5)
        mw = ProgressTrackerMiddleware(settings)
        # 10 tool-call messages → all useful → rate=1.0
        state = {"messages": [_tool_call_msg() for _ in range(10)]}
        result = mw.after_model(state, None)
        assert result is None

    def test_list_content_blocks_counted_useful(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=5, check_interval=5, min_progress_rate=0.5)
        mw = ProgressTrackerMiddleware(settings)
        # 5 messages with list content (>80 chars) → all useful
        msg = AIMessage(content=[{"type": "text", "text": "x" * 100}])
        state = {"messages": [msg for _ in range(5)]}
        result = mw.after_model(state, None)
        assert result is None

    def test_non_ai_messages_ignored_in_count(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=2, check_interval=2, min_progress_rate=0.5)
        mw = ProgressTrackerMiddleware(settings)
        # Only 1 AI message (useless) + 3 HumanMessages → total AI = 1, below warmup
        state = {
            "messages": [
                HumanMessage(content="long " * 100),
                _useless_msg(),
                HumanMessage(content="another"),
                HumanMessage(content="more"),
            ]
        }
        result = mw.after_model(state, None)
        assert result is None

    def test_stagnation_with_mixed_messages(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=2, check_interval=2, min_progress_rate=0.9)
        mw = ProgressTrackerMiddleware(settings)
        # 2 useless AI messages + interleaved HumanMessages → rate=0.0 < 0.9
        state = {
            "messages": [
                HumanMessage(content="hi"),
                _useless_msg(),
                HumanMessage(content="try again"),
                _useless_msg(),
            ]
        }
        result = mw.after_model(state, None)
        assert result is not None
        assert result["jump_to"] == "end"

    @pytest.mark.asyncio
    async def test_aafter_model_delegates(self) -> None:
        settings = ProgressTrackerSettings(warmup_calls=2, check_interval=2, min_progress_rate=0.9)
        mw = ProgressTrackerMiddleware(settings)
        # 2 useless AI messages → fires
        state = {"messages": [_useless_msg(), _useless_msg()]}
        result = await mw.aafter_model(state, None)
        assert result is not None
        assert result["jump_to"] == "end"

    def test_empty_messages_no_crash(self) -> None:
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings(warmup_calls=10, check_interval=5))
        result = mw.after_model({"messages": []}, None)
        assert result is None

    def test_stateless_across_calls(self) -> None:
        """Middleware derives state from messages — no persistent counters."""
        settings = ProgressTrackerSettings(warmup_calls=5, check_interval=5, min_progress_rate=0.5)
        mw = ProgressTrackerMiddleware(settings)
        # First call: 5 useless → stagnation
        state1 = {"messages": [_useless_msg() for _ in range(5)]}
        result1 = mw.after_model(state1, None)
        assert result1 is not None
        # Second call: 5 useful → no stagnation (independent of first call)
        state2 = {"messages": [_tool_call_msg() for _ in range(5)]}
        result2 = mw.after_model(state2, None)
        assert result2 is None


class TestPerTurnScope:
    """A checkpointed thread carries every earlier turn; only the current one may count."""

    def test_before_agent_records_the_turn_input(self) -> None:
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings())
        state = {"messages": [HumanMessage("a", id="h1"), _useless_msg(), HumanMessage("b", id="h2")]}
        assert mw.before_agent(state, None) == {"progress_tracker_turn_start_id": "h2"}

    def test_earlier_turns_do_not_read_as_stagnation(self) -> None:
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings(warmup_calls=4, check_interval=1, min_progress_rate=0.6))
        earlier = [HumanMessage("a", id="h1"), *[_useless_msg() for _ in range(6)]]
        state = {
            "messages": [*earlier, HumanMessage("b", id="h2"), _tool_call_msg(), _useless_msg()],
            "progress_tracker_turn_start_id": "h2",
        }
        assert mw.after_model(state, None) is None

    def test_stagnation_within_the_current_turn_still_triggers(self) -> None:
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings(warmup_calls=4, check_interval=1, min_progress_rate=0.6))
        state = {
            "messages": [HumanMessage("b", id="h2"), *[_useless_msg() for _ in range(4)]],
            "progress_tracker_turn_start_id": "h2",
        }
        result = mw.after_model(state, None)
        assert result is not None and result["jump_to"] == "end"

    def test_input_without_an_id_falls_back_to_the_whole_thread(self) -> None:
        """No id to anchor the turn: count everything, as before per-turn scoping."""
        mw = ProgressTrackerMiddleware(ProgressTrackerSettings(warmup_calls=4, check_interval=1, min_progress_rate=0.6))
        # Explicit ``id=None``: a message built without one is auto-assigned an id, but one restored from an older
        # checkpoint still has none.
        messages = [
            HumanMessage("a", id=None),
            *[_useless_msg() for _ in range(3)],
            HumanMessage("b", id=None),
            _useless_msg(),
        ]
        assert mw.before_agent({"messages": messages}, None) == {"progress_tracker_turn_start_id": None}
        result = mw.after_model({"messages": messages, "progress_tracker_turn_start_id": None}, None)
        assert result is not None and result["jump_to"] == "end"

    def test_a_long_checkpointed_conversation_is_never_stagnant(self) -> None:
        """Real graph + checkpointer: one terse reply per turn can never trip a 3-call warmup."""
        from itertools import count

        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
        from langgraph.checkpoint.memory import InMemorySaver

        settings = ProgressTrackerSettings(warmup_calls=3, check_interval=1, min_progress_rate=0.9)
        agent = create_agent(
            GenericFakeChatModel(messages=(_useless_msg() for _ in count())),
            tools=[],
            middleware=[ProgressTrackerMiddleware(settings)],
            checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": "t1"}}
        for turn in range(6):
            result = agent.invoke({"messages": [HumanMessage(f"turn {turn}")]}, config)
            assert ABT_RUN_WARNING_KEY not in result["messages"][-1].additional_kwargs
