"""Tests for the rollback loop handler mode."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from abt.infra.llm.constants import ABT_RUN_WARNING_KEY, ABT_RUN_WARNING_LOOP
from abt.infra.llm.loop_detection import (
    LoopDetectionMiddleware,
    LoopDetectionSettings,
)
from abt.infra.llm.loop_detection_handlers import (
    DetectorHit,
    HandlerRuntime,
    _find_rollback_checkpoint,
    _summarize_checkpoint,
    handle_rollback,
)
from abt.infra.llm.run_stop import stop_from_message

# ── Helpers ───────────────────────────────────────────────────────────────────


def _ai_msg(tool_calls: list[dict], msg_id: str = "") -> SimpleNamespace:
    tc = [SimpleNamespace(name=c["name"], args=c.get("args", {})) for c in tool_calls]
    return SimpleNamespace(type="ai", tool_calls=tc, content="", id=msg_id or None)


def _tool_msg(name: str, content: str = "result", *, msg_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="tool", name=name, content=content, status="success", id=msg_id or None)


def _error_tool_msg(name: str, content: str = "[ERROR] failed", *, msg_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="tool", name=name, content=content, status="error", id=msg_id or None)


def _empty_tool_msg(name: str, *, msg_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="tool", name=name, content="", status="success", id=msg_id or None)


def _human_msg(content: str, msg_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="human", content=content, id=msg_id or None)


def _make_state(messages: list[Any]) -> dict:
    return {"messages": messages}


def _dummy_runtime() -> None:
    return None


def _rollback_settings(**overrides) -> LoopDetectionSettings:
    base = dict(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        on_warning="rollback",
        generic_repeat=True,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=False,
    )
    base.update(overrides)
    return LoopDetectionSettings(**base)


# ── _find_rollback_checkpoint ─────────────────────────────────────────────────


def test_find_checkpoint_returns_before_duplicate_tail() -> None:
    """Duplicate tail results are the loop — checkpoint is before them."""
    msgs = [
        _tool_msg("read", "file contents", msg_id="t1"),
        _ai_msg([{"name": "search", "args": {"q": "foo"}}], msg_id="a2"),
        _tool_msg("search", "found 3 results", msg_id="t3"),
        _ai_msg([{"name": "search", "args": {"q": "foo"}}], msg_id="a4"),
        _tool_msg("search", "found 3 results", msg_id="t5"),
    ]
    # t3 and t5 have same content → duplicate tail. Checkpoint = t1 (different content before loop)
    idx = _find_rollback_checkpoint(msgs)
    assert idx == 0


def test_find_checkpoint_detects_non_adjacent_duplicate_tail() -> None:
    """Alternating A,B,A,B duplicates (interleaved, not back-to-back) must still
    be detected as a loop — checkpoint rolls back before the first occurrence of the
    content that recurs, not just the last message (which would remove nothing)."""
    msgs = [
        _tool_msg("read_file", "skillA contents", msg_id="t1"),
        _tool_msg("read_file", "skillB contents", msg_id="t2"),
        _tool_msg("read_file", "skillA contents", msg_id="t3"),  # dup of t1
        _tool_msg("read_file", "skillB contents", msg_id="t4"),  # dup of t2
    ]
    idx = _find_rollback_checkpoint(msgs)
    assert idx == 0  # before t2 (the first occurrence of the content that repeats in the tail)


def test_find_checkpoint_skips_errors() -> None:
    msgs = [
        _tool_msg("read", "file contents here", msg_id="t1"),
        _error_tool_msg("write", "[ERROR] permission denied", msg_id="t2"),
        _error_tool_msg("write", "[ERROR] permission denied", msg_id="t3"),
    ]
    idx = _find_rollback_checkpoint(msgs)
    assert idx == 0


def test_find_checkpoint_skips_empty() -> None:
    msgs = [
        _tool_msg("git", "committed", msg_id="t1"),
        _empty_tool_msg("git", msg_id="t2"),
        _empty_tool_msg("git", msg_id="t3"),
    ]
    idx = _find_rollback_checkpoint(msgs)
    assert idx == 0


def test_find_checkpoint_all_same_uses_earliest() -> None:
    """When all results are identical (stuck from the start), use earliest as last-resort."""
    msgs = [
        _tool_msg("search", "same result", msg_id="t1"),
        _tool_msg("search", "same result", msg_id="t2"),
        _tool_msg("search", "same result", msg_id="t3"),
    ]
    idx = _find_rollback_checkpoint(msgs)
    assert idx == 0


def test_find_checkpoint_no_duplicate_tail_uses_most_recent() -> None:
    """All different results → no loop tail → most recent is checkpoint."""
    msgs = [
        _tool_msg("read", "file A", msg_id="t1"),
        _tool_msg("search", "found B", msg_id="t2"),
        _tool_msg("grep", "matched C", msg_id="t3"),
    ]
    idx = _find_rollback_checkpoint(msgs)
    assert idx == 2


def test_find_checkpoint_returns_none_when_all_errors() -> None:
    msgs = [
        _error_tool_msg("task", "[ERROR] fail", msg_id="t1"),
        _error_tool_msg("task", "[ERROR] fail", msg_id="t2"),
    ]
    idx = _find_rollback_checkpoint(msgs)
    assert idx is None


def test_find_checkpoint_returns_none_on_empty_messages() -> None:
    assert _find_rollback_checkpoint([]) is None


# ── _summarize_checkpoint ─────────────────────────────────────────────────────


def test_summarize_short_content() -> None:
    msg = _tool_msg("git", "3 files changed")
    assert _summarize_checkpoint(msg) == "3 files changed"


def test_summarize_truncates_long_content() -> None:
    msg = _tool_msg("read", "x" * 500)
    summary = _summarize_checkpoint(msg)
    assert len(summary) <= 300
    assert summary.endswith("...")


def test_summarize_empty_content() -> None:
    msg = _tool_msg("git", "")
    assert _summarize_checkpoint(msg) == "(tool completed successfully)"


# ── handle_rollback ───────────────────────────────────────────────────────────


def test_handle_rollback_removes_messages_after_checkpoint() -> None:
    msgs = [
        _tool_msg("search", "useful data", msg_id="t1"),
        _ai_msg([{"name": "search", "args": {"q": "foo"}}], msg_id="a2"),
        _tool_msg("search", "same old", msg_id="t3"),
        _ai_msg([{"name": "search", "args": {"q": "foo"}}], msg_id="a4"),
    ]
    hit = DetectorHit(level="warn", detector="generic_repeat", reason="3x repeat", mode="rollback")
    runtime = HandlerRuntime()

    result = handle_rollback(hit, msgs, runtime=runtime)

    assert result is not None
    injected = result["messages"]
    # Two different tool results (no dup tail) → checkpoint is most recent (t3, idx 2)
    # Messages after idx 2: a4 → removed
    from langchain_core.messages import RemoveMessage

    remove_msgs = [m for m in injected if isinstance(m, RemoveMessage)]
    human_msgs = [m for m in injected if not isinstance(m, RemoveMessage)]
    assert len(remove_msgs) == 1
    assert remove_msgs[0].id == "a4"
    assert len(human_msgs) == 1
    assert "[loop_detection:rollback]" in human_msgs[0].content
    assert "different strategy" in human_msgs[0].content
    assert runtime.rolled_back == ["generic_repeat"]


def test_handle_rollback_removes_interleaved_duplicate_reads() -> None:
    """Rollback must not be a no-op for interleaved A,B,A,B duplicates."""
    msgs = [
        _tool_msg("read_file", "skillA contents", msg_id="t1"),
        _tool_msg("read_file", "skillB contents", msg_id="t2"),
        _tool_msg("read_file", "skillA contents", msg_id="t3"),
        _tool_msg("read_file", "skillB contents", msg_id="t4"),
    ]
    hit = DetectorHit(level="warn", detector="same_tool_repeat", reason="4x read_file", mode="rollback")
    runtime = HandlerRuntime()

    result = handle_rollback(hit, msgs, runtime=runtime)

    assert result is not None
    from langchain_core.messages import RemoveMessage

    remove_msgs = [m for m in result["messages"] if isinstance(m, RemoveMessage)]
    assert {m.id for m in remove_msgs} == {"t2", "t3", "t4"}


def test_handle_rollback_second_critical_from_the_same_detector_ends_the_run() -> None:
    msgs = [_tool_msg("search", "result", msg_id="t1")]
    hit = DetectorHit(level="critical", detector="generic_repeat", reason="repeat", mode="rollback")
    runtime = HandlerRuntime(rolled_back=["generic_repeat"])

    result = handle_rollback(hit, msgs, runtime=runtime)

    assert result.get("jump_to") == "end"
    assert runtime.run_blocked is True
    closing = result["messages"][0]
    assert closing.additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP
    # The guard's diagnostics ride in the typed stop, never in the answer text.
    assert closing.content == ""
    assert stop_from_message(closing).detector == "generic_repeat"


def test_handle_rollback_warning_after_a_spent_rollback_only_advises() -> None:
    msgs = [_tool_msg("search", "result", msg_id="t1")]
    hit = DetectorHit(level="warn", detector="generic_repeat", reason="repeat", mode="rollback")
    runtime = HandlerRuntime(rolled_back=["generic_repeat"])

    result = handle_rollback(hit, msgs, runtime=runtime)

    assert result.get("jump_to") is None
    assert runtime.run_blocked is False
    assert "[loop_detection:generic_repeat]" in result["messages"][0].content


def test_handle_rollback_allowance_is_per_detector() -> None:
    """Another detector's rollback must not read as "the loop persists" for this one."""
    msgs = [_tool_msg("search", "initial", msg_id="t1"), _tool_msg("search", "more", msg_id="t2")]
    hit = DetectorHit(level="critical", detector="ping_pong", reason="a<->b", mode="rollback")
    runtime = HandlerRuntime(rolled_back=["same_tool_repeat_any_args"])

    result = handle_rollback(hit, msgs, runtime=runtime)

    assert result.get("jump_to") is None
    assert runtime.rolled_back == ["same_tool_repeat_any_args", "ping_pong"]
    assert runtime.run_blocked is False


def test_handle_rollback_without_a_checkpoint_ends_at_critical_and_advises_at_warn() -> None:
    msgs = [
        _error_tool_msg("task", "[ERROR] fail", msg_id="t1"),
        _error_tool_msg("task", "[ERROR] fail", msg_id="t2"),
    ]
    warn = DetectorHit(level="warn", detector="tool_error_repeat", reason="errors", mode="rollback")
    critical = DetectorHit(level="critical", detector="tool_error_repeat", reason="errors", mode="rollback")

    runtime = HandlerRuntime()
    assert handle_rollback(warn, msgs, runtime=runtime).get("jump_to") is None
    assert runtime.run_blocked is False

    result = handle_rollback(critical, msgs, runtime=runtime)
    assert result.get("jump_to") == "end"
    assert runtime.run_blocked is True


def test_handle_rollback_injects_recovery_even_when_nothing_to_remove() -> None:
    # Checkpoint is the last message — nothing to remove but still inject recovery prompt
    msgs = [_tool_msg("git", "done", msg_id="t1")]
    hit = DetectorHit(level="warn", detector="generic_repeat", reason="repeat", mode="rollback")
    runtime = HandlerRuntime()

    result = handle_rollback(hit, msgs, runtime=runtime)

    assert result is not None
    assert result.get("jump_to") is None, "Should not terminate — inject recovery and continue"
    human_msgs = [m for m in result["messages"] if getattr(m, "type", "") == "human"]
    assert len(human_msgs) == 1
    assert "[loop_detection:rollback]" in human_msgs[0].content
    assert runtime.rolled_back == ["generic_repeat"]


def test_handle_rollback_skips_messages_without_id() -> None:
    msgs = [
        _tool_msg("search", "initial findings", msg_id="t1"),
        _ai_msg([{"name": "search", "args": {}}]),  # no id
        _tool_msg("search", "new data", msg_id="t3"),
        SimpleNamespace(type="ai", tool_calls=None, content="thinking", id="a4"),
    ]
    hit = DetectorHit(level="warn", detector="generic_repeat", reason="repeat", mode="rollback")
    runtime = HandlerRuntime()

    result = handle_rollback(hit, msgs, runtime=runtime)
    assert result is not None
    from langchain_core.messages import RemoveMessage

    remove_msgs = [m for m in result["messages"] if isinstance(m, RemoveMessage)]
    # No duplicate tail (different content) → checkpoint is t3 (idx 2)
    # Only a4 (idx 3) has an id after checkpoint; ai_msg at idx 1 has no id → skipped
    assert len(remove_msgs) == 1
    assert remove_msgs[0].id == "a4"


# ── Integration via LoopDetectionMiddleware ───────────────────────────────────


def test_middleware_rollback_on_warning_fires() -> None:
    settings = _rollback_settings()
    mw = LoopDetectionMiddleware(settings)

    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}], msg_id=f"a{i}") for i in range(3)]
    # Insert a tool result before the repeats so checkpoint exists
    msgs_with_checkpoint = [
        _tool_msg("grep", "initial results", msg_id="t0"),
        *msgs,
    ]
    result = mw.before_model(_make_state(msgs_with_checkpoint), _dummy_runtime())

    assert result is not None
    assert result.get("jump_to") is None
    from langchain_core.messages import RemoveMessage

    has_remove = any(isinstance(m, RemoveMessage) for m in result.get("messages", []))
    has_recovery = any(
        getattr(m, "type", "") == "human" and "[loop_detection:rollback]" in getattr(m, "content", "")
        for m in result.get("messages", [])
        if not isinstance(m, RemoveMessage)
    )
    assert has_remove or has_recovery


def test_middleware_rollback_on_critical() -> None:
    settings = _rollback_settings(on_critical="rollback")
    mw = LoopDetectionMiddleware(settings)

    msgs = [
        _tool_msg("grep", "found something", msg_id="t0"),
    ]
    msgs.extend(_ai_msg([{"name": "grep", "args": {"q": "foo"}}], msg_id=f"a{i}") for i in range(5))

    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    from langchain_core.messages import RemoveMessage

    has_remove = any(isinstance(m, RemoveMessage) for m in result.get("messages", []))
    has_recovery = any(
        not isinstance(m, RemoveMessage) and "[loop_detection:rollback]" in str(getattr(m, "content", ""))
        for m in result.get("messages", [])
    )
    assert has_remove or has_recovery


@pytest.mark.asyncio
async def test_middleware_rollback_async_path() -> None:
    settings = _rollback_settings()
    mw = LoopDetectionMiddleware(settings)

    msgs = [
        _tool_msg("grep", "useful data", msg_id="t0"),
        *[_ai_msg([{"name": "grep", "args": {"q": "foo"}}], msg_id=f"a{i}") for i in range(3)],
    ]
    result = await mw.abefore_model(_make_state(msgs), _dummy_runtime())

    assert result is not None
    assert result.get("jump_to") is None
    from langchain_core.messages import RemoveMessage

    has_remove = any(isinstance(m, RemoveMessage) for m in result.get("messages", []))
    assert has_remove


def test_resolve_settings_accepts_rollback_on_warning() -> None:
    from abt.infra.llm.loop_detection import resolve_loop_detection_settings

    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "on_warning": "rollback"},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_warning == "rollback"


def test_resolve_settings_accepts_rollback_on_critical() -> None:
    from abt.infra.llm.loop_detection import resolve_loop_detection_settings

    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "on_critical": "rollback"},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_critical == "rollback"


# ── Turn scoping on a checkpointed thread ─────────────────────────────────────


def _start_turn(mw: LoopDetectionMiddleware, messages: list[Any]) -> dict:
    state = _make_state(messages)
    state.update(mw.before_agent(state, _dummy_runtime()) or {})
    return state


def _delegating_turn(n: int) -> list[Any]:
    """One healthy manager turn: delegate via ``task``, answer via the response schema."""
    return [
        _human_msg(f"turn {n} input " + "x" * 200, msg_id=f"h{n}"),
        _ai_msg([{"name": "task", "args": {"n": n}}], msg_id=f"a{n}a"),
        _tool_msg("task", f"subagent result {n}", msg_id=f"t{n}a"),
        _ai_msg([{"name": "Response", "args": {"n": n}}], msg_id=f"a{n}b"),
        _tool_msg("Response", f"posted {n}", msg_id=f"t{n}b"),
    ]


def test_before_agent_records_the_turn_input() -> None:
    mw = LoopDetectionMiddleware(_rollback_settings())
    state = _start_turn(mw, [*_delegating_turn(1), _human_msg("follow-up", msg_id="h2")])
    assert state["loop_detection_turn_start_id"] == "h2"


def test_current_turn_messages_falls_back_to_the_whole_thread() -> None:
    from abt.infra.llm.loop_detection.middleware import current_turn_messages

    msgs = _delegating_turn(1)
    assert current_turn_messages(msgs, None) == msgs
    assert current_turn_messages(msgs, "gone") == msgs
    assert current_turn_messages(msgs, "t1a") == msgs[2:]


def test_thread_chars_ignores_earlier_turns_and_keeps_the_follow_up() -> None:
    """Turn 1 alone was near the threshold, so the follow-up crossed it: only the current turn counts."""
    mw = LoopDetectionMiddleware(_rollback_settings(generic_repeat=False, thread_chars_threshold=400))
    thread = [*_delegating_turn(1), _human_msg("answers: " + "y" * 250, msg_id="h2")]

    # Without the turn boundary the detector counts turn 1 as well, so it fires on the follow-up alone.
    assert mw.before_model(_make_state(thread), _dummy_runtime()) is not None

    assert mw.before_model(_start_turn(mw, thread), _dummy_runtime()) is None


def test_ping_pong_does_not_count_earlier_turns() -> None:
    """Two healthy delegating turns leave a task↔Response tail of 4 — not a loop."""
    mw = LoopDetectionMiddleware(_rollback_settings(generic_repeat=False, ping_pong=True))
    thread = [*_delegating_turn(1), *_delegating_turn(2), _human_msg("third ask", msg_id="h3")]

    assert mw.before_model(_make_state(thread), _dummy_runtime()) is not None
    assert mw.before_model(_start_turn(mw, thread), _dummy_runtime()) is None


def test_rollback_inside_a_turn_never_removes_its_input() -> None:
    """The duplicate tool result also occurs in turn 1; the rollback must stop at turn 2's input."""
    mw = LoopDetectionMiddleware(_rollback_settings())
    turn1 = [
        _human_msg("turn 1", msg_id="h1"),
        _ai_msg([{"name": "read", "args": {"p": "skill"}}], msg_id="a1"),
        _tool_msg("read", "skill contents", msg_id="t1"),
    ]
    turn2 = [
        _human_msg("turn 2", msg_id="h2"),
        _ai_msg([{"name": "read", "args": {"p": "skill"}}], msg_id="a2"),
        _tool_msg("read", "skill contents", msg_id="t2"),
        _ai_msg([{"name": "read", "args": {"p": "skill"}}], msg_id="a3"),
        _tool_msg("read", "skill contents", msg_id="t3"),
        _ai_msg([{"name": "read", "args": {"p": "skill"}}], msg_id="a4"),
        _tool_msg("read", "skill contents", msg_id="t4"),
    ]
    state = _start_turn(mw, [*turn1, turn2[0]])
    state["messages"] = [*turn1, *turn2]

    result = mw.before_model(state, _dummy_runtime())

    assert result is not None
    from langchain_core.messages import RemoveMessage

    assert {m.id for m in result["messages"] if isinstance(m, RemoveMessage)} == {"a3", "t3", "a4", "t4"}


# ── A size advisory is not a loop ─────────────────────────────────────────────


def test_thread_size_never_inherits_rollback() -> None:
    """``thread_chars`` measures size: rolling back to the last productive step cannot shrink it."""
    settings = _rollback_settings(on_critical="rollback", thread_chars_threshold=100)
    assert settings.on_warning_for("thread_chars") == "advise"
    assert settings.on_critical_for("thread_chars") == "synthesize"
    assert settings.on_warning_for("generic_repeat") == "rollback"


def test_a_size_advisory_after_a_repetition_rollback_does_not_end_the_run() -> None:
    """A run that rolled back once for a repetition detector, then grew past ``thread_chars``.

    The size advisory must not reach ``handle_rollback`` with the one allowance already spent, or it ends
    the run as "loop persists" and hands that sentence to the next agent as its answer.
    """
    settings = _rollback_settings(
        generic_repeat=False,
        same_tool_repeat_any_args=True,
        warn_threshold=3,
        critical_threshold=9,
        thread_chars_threshold=800,
    )
    mw = LoopDetectionMiddleware(settings)
    state = _start_turn(mw, [_human_msg("question", msg_id="h1")])
    for i in range(3):
        state["messages"] += [_ai_msg([{"name": "repo_search", "args": {"q": str(i)}}], msg_id=f"a{i}")]
        state["messages"] += [_tool_msg("repo_search", f"result {i}", msg_id=f"t{i}")]

    first = mw.before_model(state, _dummy_runtime())
    assert first is not None
    assert first["loop_detection_rolled_back"] == ["same_tool_repeat_any_args"]
    assert first.get("jump_to") is None
    state.update(first)

    state["messages"] += [_ai_msg([{"name": "file_read", "args": {}}], msg_id="a9")]
    state["messages"] += [_tool_msg("file_read", "z" * 600, msg_id="t9")]
    second = mw.before_model(state, _dummy_runtime())

    assert second is not None
    assert second.get("jump_to") is None
    assert second["loop_detection_run_blocked"] is False
    assert "thread_chars" in second["messages"][0].content
