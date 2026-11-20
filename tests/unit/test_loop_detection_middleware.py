"""Tests for LoopDetectionMiddleware and its three detectors."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from abt.infra.llm.constants import ABT_RUN_WARNING_KEY, ABT_RUN_WARNING_LOOP
from abt.infra.llm.loop_detection import (
    LoopDetectionMiddleware,
    LoopDetectionSettings,
    PerDetectorSettings,
    resolve_loop_detection_settings,
)
from abt.infra.llm.loop_detection.detectors import DetectorEngine
from abt.infra.llm.loop_detection.message_parsing import (
    count_ping_pong_tail,
    extract_tool_calls,
    extract_tool_results,
)
from abt.infra.llm.run_stop import stop_from_message

# ── Helpers ───────────────────────────────────────────────────────────────────


def _ai_msg(tool_calls: list[dict]) -> SimpleNamespace:
    """Fake AI message with tool calls."""
    tc = [SimpleNamespace(name=c["name"], args=c.get("args", {})) for c in tool_calls]
    return SimpleNamespace(type="ai", tool_calls=tc)


def _ai_msg_no_tools(content: str = "done") -> SimpleNamespace:
    return SimpleNamespace(type="ai", tool_calls=None, content=content)


def _tool_msg(name: str, content: str = "result") -> SimpleNamespace:
    return SimpleNamespace(type="tool", name=name, content=content)


def _human_msg(content: str) -> SimpleNamespace:
    return SimpleNamespace(type="human", content=content)


def _make_state(messages: list[Any]) -> dict:
    return {"messages": messages}


def _dummy_runtime() -> None:
    return None


def _default_settings(**overrides) -> LoopDetectionSettings:
    return LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=True,
        poll_no_progress=True,
        ping_pong=True,
        **overrides,
    )


# ── extract_tool_calls ───────────────────────────────────────────────────────


def test_extract_tool_calls_empty() -> None:
    assert extract_tool_calls([]) == []


def test_extract_tool_calls_from_ai_messages() -> None:
    msgs = [
        _ai_msg([{"name": "grep", "args": {"q": "foo"}}]),
        _ai_msg([{"name": "grep", "args": {"q": "foo"}}]),
    ]
    pairs = extract_tool_calls(msgs)
    assert len(pairs) == 2
    assert pairs[0][0] == "grep"
    assert pairs[0][1] == pairs[1][1]  # Same args → same hash


def test_extract_tool_calls_stops_at_final_ai_message() -> None:
    msgs = [
        _ai_msg([{"name": "search", "args": {}}]),
        _ai_msg_no_tools("Final answer"),  # stops scan here going backwards
        _ai_msg([{"name": "grep", "args": {}}]),
    ]
    pairs = extract_tool_calls(msgs)
    # Only the last tool call before the final answer counts
    assert len(pairs) == 1
    assert pairs[0][0] == "grep"


# ── extract_tool_results ─────────────────────────────────────────────────────


def test_extract_tool_results_empty() -> None:
    assert extract_tool_results([]) == []


def test_extract_tool_results_from_tool_messages() -> None:
    msgs = [
        _tool_msg("status_check", "pending"),
        _tool_msg("status_check", "pending"),
    ]
    results = extract_tool_results(msgs)
    assert len(results) == 2
    assert results[0][0] == "status_check"
    assert results[0][1] == results[1][1]  # Same content → same hash


# ── count_ping_pong_tail ─────────────────────────────────────────────────────


def test_count_ping_pong_tail_empty() -> None:
    assert count_ping_pong_tail([]) == 0


def test_count_ping_pong_tail_no_alternation() -> None:
    assert count_ping_pong_tail(["a", "a", "a"]) == 0


def test_count_ping_pong_tail_simple() -> None:
    assert count_ping_pong_tail(["a", "b", "a", "b"]) == 4


def test_count_ping_pong_tail_partial() -> None:
    assert count_ping_pong_tail(["x", "a", "b", "a", "b", "a"]) == 5


# ── generic_repeat detector ───────────────────────────────────────────────────


def test_generic_repeat_below_warn_threshold() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 2
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None


def test_generic_repeat_at_warn_threshold_injects_human_message() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 3
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    injected = result.get("messages", [])
    assert len(injected) == 1
    assert injected[0].type == "human"
    assert "grep" in injected[0].content
    assert (
        injected[0].additional_kwargs.get("abt_loop_detection_dedup", "").startswith("[loop_detection:generic_repeat]")
    )


def test_generic_repeat_warn_deduplicated_on_second_call() -> None:
    """Warn is not duplicated even though the repeat count grows."""
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 3
    result1 = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result1 is not None
    warn_msg = result1["messages"][0]
    # Agent ignores the warning and keeps calling — count grows from 3 to 4.
    # Dedup should still prevent a second warning (prefix matches).
    msgs_with_warn = [*msgs, warn_msg, _ai_msg([{"name": "grep", "args": {"q": "foo"}}])]
    result2 = mw.before_model(_make_state(msgs_with_warn), _dummy_runtime())
    assert result2 is None or "jump_to" not in (result2 or {})


def test_generic_repeat_at_critical_threshold_jumps_to_end() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 5
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    injected = result.get("messages", [])
    assert len(injected) == 1
    assert injected[0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP


def test_generic_repeat_counts_only_consecutive_tail() -> None:
    """Interleaved different tool calls should NOT accumulate into the repeat count."""
    settings = LoopDetectionSettings(enabled=True, warn_threshold=3, critical_threshold=5, ping_pong=False)
    mw = LoopDetectionMiddleware(settings)
    msgs = [
        _ai_msg([{"name": "grep", "args": {"q": "foo"}}]),
        _ai_msg([{"name": "read", "args": {"path": "/a"}}]),
        _ai_msg([{"name": "grep", "args": {"q": "foo"}}]),
        _ai_msg([{"name": "read", "args": {"path": "/b"}}]),
        _ai_msg([{"name": "grep", "args": {"q": "foo"}}]),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    # Tail-consecutive count for grep("foo") is 1 (only the last), NOT 3
    assert result is None


def test_state_from_one_invocation_never_leaks_into_a_fresh_one() -> None:
    """Failure mode: a critical hit's run_blocked/synthesis_requested leaking into
    a later — or concurrent — dispatch of the same subagent, reused instance) is now
    structurally impossible: this middleware holds no per-run instance state at all — see
    module docstring on ``_LoopDetectionState``. Every flag lives in the caller-supplied
    ``state`` dict, and a fresh dispatch starts from fresh graph state regardless of how
    many times this same middleware instance was invoked before."""
    settings = LoopDetectionSettings(enabled=True, warn_threshold=3, critical_threshold=5, generic_repeat=True)
    mw = LoopDetectionMiddleware(settings)
    first_run_msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 5
    first = mw.before_model(_make_state(first_run_msgs), _dummy_runtime())
    assert first is not None
    assert first["loop_detection_run_blocked"] is True  # default on_critical=terminate

    # A second, unrelated invocation gets its own fresh state dict — `first`'s update was
    # never written back onto `mw` itself, so there is nothing to leak.
    unrelated_msgs = [_human_msg("totally unrelated question"), _ai_msg_no_tools("a genuine unrelated answer")]
    assert mw.before_model(_make_state(unrelated_msgs), _dummy_runtime()) is None
    assert mw.after_model(_make_state(unrelated_msgs), _dummy_runtime()) is None


def test_before_agent_resets_stale_flags_from_a_persisted_checkpoint() -> None:
    """abt attaches a real checkpointer (memory/sqlite/bedrock_agentcore) to every run by
    default, so graph state — unlike the ContextVar it replaced — CAN survive past a run:
    a long-lived thread's prior checkpoint may still carry `run_blocked`/`synthesis_requested`
    from an earlier, already-completed turn. Without a reset, a brand new, unrelated turn on
    the same thread would inherit detection being silently disabled (or a bogus forced exit).
    `before_agent` must wipe these on every fresh entry from START."""
    settings = LoopDetectionSettings(enabled=True, warn_threshold=3, critical_threshold=5, generic_repeat=True)
    mw = LoopDetectionMiddleware(settings)
    stale_state = _make_state([])
    stale_state["loop_detection_run_blocked"] = True
    stale_state["loop_detection_synthesis_requested"] = True
    stale_state["loop_detection_synthesis_exits_run"] = False
    stale_state["loop_detection_rolled_back"] = ["generic_repeat"]

    assert mw.before_agent(stale_state, _dummy_runtime()) == {
        "loop_detection_synthesis_requested": False,
        "loop_detection_synthesis_exits_run": True,
        "loop_detection_run_blocked": False,
        "loop_detection_rolled_back": [],
        "loop_detection_stop_detector": "",
        "loop_detection_stop_reason": "",
        "loop_detection_turn_start_id": None,
    }


@pytest.mark.asyncio
async def test_abefore_agent_resets_stale_flags_from_a_persisted_checkpoint() -> None:
    settings = LoopDetectionSettings(enabled=True, warn_threshold=3, critical_threshold=5, generic_repeat=True)
    mw = LoopDetectionMiddleware(settings)
    stale_state = _make_state([])
    stale_state["loop_detection_run_blocked"] = True
    stale_state["loop_detection_synthesis_requested"] = True

    reset = await mw.abefore_agent(stale_state, _dummy_runtime())
    assert reset is not None
    assert reset["loop_detection_run_blocked"] is False
    assert reset["loop_detection_synthesis_requested"] is False


@pytest.mark.asyncio
async def test_concurrent_async_invocations_of_the_same_instance_do_not_share_state() -> None:
    """Parallel `task`-tool calls to the *same* subagent type in one
    turn run concurrently (LangGraph's ToolNode gathers/thread-pools them), sharing this
    same compiled subagent's middleware instance. A critical hit tripped by one
    concurrently-running invocation must not suppress detection in a sibling invocation
    running at the same time. With per-run state living in the `state` dict LangGraph
    passes to each invocation (never on `mw` itself), this holds by construction — no
    ContextVar or other explicit isolation mechanism is needed."""
    settings = LoopDetectionSettings(enabled=True, warn_threshold=3, critical_threshold=5, generic_repeat=True)
    mw = LoopDetectionMiddleware(settings)

    async def invocation_a() -> dict[str, Any] | None:
        msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 5
        await asyncio.sleep(0.02)  # keep A running while B starts and finishes
        return await mw.abefore_model(_make_state(msgs), _dummy_runtime())

    async def invocation_b() -> dict[str, Any] | None:
        await asyncio.sleep(0.005)  # start after A has already tripped its critical hit
        return await mw.abefore_model(_make_state([_human_msg("unrelated question")]), _dummy_runtime())

    a_result, b_result = await asyncio.gather(invocation_a(), invocation_b())

    assert a_result is not None and a_result["loop_detection_run_blocked"] is True
    assert b_result is None  # not suppressed by A's concurrently-running hit


def test_concurrent_thread_pool_invocations_of_the_same_instance_do_not_share_state() -> None:
    """Sync counterpart of the asyncio.gather test above: LangGraph's sync `ToolNode`
    path runs parallel tool calls in a `ThreadPoolExecutor`, not `asyncio.gather`. Same
    guarantee, same reason: per-run state lives in each call's own `state` dict."""
    settings = LoopDetectionSettings(enabled=True, warn_threshold=3, critical_threshold=5, generic_repeat=True)
    mw = LoopDetectionMiddleware(settings)
    a_ready = threading.Event()
    b_done = threading.Event()

    def invocation_a() -> dict[str, Any] | None:
        msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 5
        result = mw.before_model(_make_state(msgs), _dummy_runtime())
        a_ready.set()
        b_done.wait(timeout=5)
        return result

    def invocation_b() -> dict[str, Any] | None:
        a_ready.wait(timeout=5)  # start only after A has already tripped its critical hit
        result = mw.before_model(_make_state([_human_msg("unrelated question")]), _dummy_runtime())
        b_done.set()
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(invocation_a)
        fut_b = pool.submit(invocation_b)
        a_result = fut_a.result(timeout=5)
        b_result = fut_b.result(timeout=5)

    assert a_result is not None and a_result["loop_detection_run_blocked"] is True
    assert b_result is None  # not suppressed by A's concurrently-running hit


# ── poll_no_progress detector ─────────────────────────────────────────────────


def test_poll_no_progress_ignores_non_polling_tools() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_tool_msg("get_data", "same_result")] * 5
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None


def test_poll_no_progress_warn_on_polling_tool_same_result() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_tool_msg("status_check", "pending")] * 3
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    injected = result.get("messages", [])
    assert any("status_check" in str(m.content) for m in injected)


def test_poll_no_progress_critical_jumps_to_end() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [_tool_msg("health_check", "unhealthy")] * 5
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"


def test_poll_no_progress_different_results_no_trigger() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [
        _tool_msg("check", "pending"),
        _tool_msg("check", "running"),
        _tool_msg("check", "done"),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None


def test_poll_no_progress_counts_only_consecutive_tail() -> None:
    """Intermixed different results break the consecutive chain."""
    mw = LoopDetectionMiddleware(_default_settings())  # warn=3
    msgs = [
        _tool_msg("status_check", "pending"),
        _tool_msg("status_check", "running"),
        _tool_msg("status_check", "pending"),
        _tool_msg("status_check", "pending"),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    # Tail-consecutive "pending" count is 2, which is below warn_threshold=3
    assert result is None


# ── ping_pong detector ────────────────────────────────────────────────────────


def test_ping_pong_below_warn_threshold() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    msgs = [
        _ai_msg([{"name": "A", "args": {}}]),
        _ai_msg([{"name": "B", "args": {}}]),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None


def test_ping_pong_at_warn_threshold() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    # 3 alternations = A,B,A (3 calls = length 3 but we need ≥4 for the detector)
    # length=4 means A,B,A,B which > warn_threshold=3
    msgs = [
        _ai_msg([{"name": "A", "args": {}}]),
        _ai_msg([{"name": "B", "args": {}}]),
        _ai_msg([{"name": "A", "args": {}}]),
        _ai_msg([{"name": "B", "args": {}}]),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    # warn_threshold=3 < ping_pong_len=4, but < critical=5 → HumanMessage warning
    injected = result.get("messages", [])
    assert len(injected) == 1
    assert injected[0].type == "human"


def test_ping_pong_critical_threshold_jumps_to_end() -> None:
    mw = LoopDetectionMiddleware(_default_settings())
    # Use unique args per call so generic_repeat doesn't fire before ping_pong.
    msgs = [_ai_msg([{"name": "A" if i % 2 == 0 else "B", "args": {"call_id": i}}]) for i in range(6)]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    injected = result.get("messages", [])
    assert injected[0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP


def test_ping_pong_warn_dedup_skips_repeat_injection() -> None:
    """Prior ping-pong warning with matching dedup prefix must not be re-injected."""
    from abt.infra.llm.loop_detection_handlers import advise_message

    mw = LoopDetectionMiddleware(_default_settings())
    prior = SimpleNamespace(
        type="human",
        content=advise_message("ping_pong", "'A↔B' have alternated 4 times. (prior)"),
    )
    msgs = [
        _ai_msg([{"name": "A", "args": {}}]),
        _ai_msg([{"name": "B", "args": {}}]),
        _ai_msg([{"name": "A", "args": {}}]),
        _ai_msg([{"name": "B", "args": {}}]),
        prior,
    ]
    assert mw.before_model(_make_state(msgs), _dummy_runtime()) is None


def test_loop_detection_init_adjusts_critical_when_misconfigured() -> None:
    mw = LoopDetectionMiddleware(LoopDetectionSettings(warn_threshold=10, critical_threshold=5))
    assert mw.settings.critical_threshold == 11


# ── async path ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_loop_detection_async_mirrors_sync() -> None:
    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 5
    state = _make_state(msgs)
    sync_mw = LoopDetectionMiddleware(_default_settings())
    async_mw = LoopDetectionMiddleware(_default_settings())
    sync_result = sync_mw.before_model(state, _dummy_runtime())
    async_result = await async_mw.abefore_model(state, _dummy_runtime())
    assert sync_result is not None and async_result is not None
    assert sync_result.get("jump_to") == async_result.get("jump_to") == "end"
    assert sync_result["messages"][0].content == async_result["messages"][0].content
    assert sync_result["messages"][0].additional_kwargs == async_result["messages"][0].additional_kwargs


# ── resolve_loop_detection_settings ──────────────────────────────────────────


def test_resolve_loop_detection_settings_none_when_both_none() -> None:
    assert resolve_loop_detection_settings(project_loop_detection=None, agent_loop_detection=None) is None


def test_resolve_loop_detection_settings_none_when_enabled_false() -> None:
    assert (
        resolve_loop_detection_settings(
            project_loop_detection={"enabled": False},
            agent_loop_detection=None,
        )
        is None
    )


def test_resolve_loop_detection_settings_enabled_true() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "warn_threshold": 4, "critical_threshold": 8},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.enabled is True
    assert s.warn_threshold == 4
    assert s.critical_threshold == 8


def test_resolve_loop_detection_settings_agent_overrides_project() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "warn_threshold": 4, "critical_threshold": 8},
        agent_loop_detection={"warn_threshold": 2, "critical_threshold": 6},
    )
    assert s is not None
    assert s.warn_threshold == 2
    assert s.critical_threshold == 6


def test_resolve_loop_detection_settings_agent_can_disable_project() -> None:
    result = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "warn_threshold": 4, "critical_threshold": 8},
        agent_loop_detection={"enabled": False},
    )
    assert result is None


def test_resolve_loop_detection_settings_corrects_invalid_threshold() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "warn_threshold": 10, "critical_threshold": 5},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.critical_threshold > s.warn_threshold


def test_resolve_loop_detection_settings_detectors_subset() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "detectors": {"generic_repeat": True, "poll_no_progress": False, "ping_pong": True},
        },
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.generic_repeat is True
    assert s.poll_no_progress is False
    assert s.ping_pong is True


def test_resolve_loop_detection_settings_per_detector_thresholds() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "warn_threshold": 4,
            "critical_threshold": 7,
            "detectors": {
                "empty_tool_output": {"warn_threshold": 3, "critical_threshold": 5},
            },
        },
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.thresholds_for("generic_repeat") == (4, 7)
    assert s.thresholds_for("empty_tool_output") == (3, 5)


def test_resolve_loop_detection_settings_merges_detector_maps() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "warn_threshold": 4,
            "critical_threshold": 7,
            "detectors": {
                "generic_repeat": True,
                "empty_tool_output": {"warn_threshold": 3, "critical_threshold": 5},
            },
        },
        agent_loop_detection={
            "detectors": {
                "empty_tool_output": {"warn_threshold": 2},
            },
        },
    )
    assert s is not None
    assert s.generic_repeat is True
    assert s.thresholds_for("empty_tool_output") == (2, 5)


def test_per_detector_thresholds_used_at_runtime() -> None:
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=4,
        critical_threshold=7,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
        detector_thresholds={"empty_tool_output": PerDetectorSettings(warn_threshold=3, critical_threshold=5)},
    )
    mw = LoopDetectionMiddleware(settings)
    msgs = [SimpleNamespace(type="tool", name="git_exec", content="", status="success")] * 3
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert "empty_tool_output" in result["messages"][0].content


@pytest.mark.parametrize("enabled", ["off", "0", "no", False, 0])
def test_resolve_loop_detection_settings_disabled_enabled_values(enabled: object) -> None:
    assert (
        resolve_loop_detection_settings(
            project_loop_detection={"enabled": enabled, "warn_threshold": 5},
            agent_loop_detection=None,
        )
        is None
    )


def test_resolve_loop_detection_settings_coerces_string_false() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "detectors": {
                "generic_repeat": "false",
                "poll_no_progress": "0",
                "ping_pong": "off",
                "tool_error_repeat": "no",
                "empty_tool_output": "off",
            },
        },
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.generic_repeat is False
    assert s.poll_no_progress is False
    assert s.ping_pong is False
    assert s.tool_error_repeat is False
    assert s.empty_tool_output is False


# ── empty_tool_output detector ────────────────────────────────────────────────


def _empty_tool_msg(name: str, content: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="tool", name=name, content=content, status="success")


def _empty_only_settings(**overrides) -> LoopDetectionSettings:
    base = dict(
        enabled=True,
        warn_threshold=4,
        critical_threshold=7,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
    )
    base.update(overrides)
    return LoopDetectionSettings(**base)


def test_empty_tool_output_below_warn_threshold() -> None:
    """Three empties with warn=4 → no action."""
    mw = LoopDetectionMiddleware(_empty_only_settings())
    msgs = [_empty_tool_msg("git_exec", "")] * 3
    assert mw.before_model(_make_state(msgs), _dummy_runtime()) is None


def test_empty_tool_output_warn_not_critical() -> None:
    """Four empties with warn=4 → HumanMessage advisory, not jump_to end."""
    mw = LoopDetectionMiddleware(_empty_only_settings())
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert len(result.get("messages", [])) == 1
    assert result["messages"][0].type == "human"
    assert "git_exec" in result["messages"][0].content


def test_empty_tool_output_critical_at_seven() -> None:
    mw = LoopDetectionMiddleware(_empty_only_settings())
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"


def test_empty_tool_output_ok_result_resets_count() -> None:
    mw = LoopDetectionMiddleware(_empty_only_settings(warn_threshold=3, critical_threshold=5))
    msgs = [_empty_tool_msg("git_exec", "") for _ in range(3)]
    msgs.append(_ok_tool_msg("git_exec", "found PR #1003"))
    msgs.extend(_empty_tool_msg("git_exec", "") for _ in range(2))
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None, "ok result should reset consecutive empty count; 2 empties after reset < warn=3"


def test_empty_tool_output_interleaved_other_tools() -> None:
    mw = LoopDetectionMiddleware(_empty_only_settings(warn_threshold=3, critical_threshold=5))
    msgs = [
        _empty_tool_msg("git_exec"),
        _ok_tool_msg("read_file"),
        _empty_tool_msg("git_exec"),
        _ok_tool_msg("read_file"),
        _empty_tool_msg("git_exec"),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None


def test_empty_tool_output_error_message_not_empty() -> None:
    mw = LoopDetectionMiddleware(_empty_only_settings())
    msgs = [_empty_tool_msg("git_exec", "Error: no results found")] * 10
    assert mw.before_model(_make_state(msgs), _dummy_runtime()) is None


# ── tool_error_repeat detector ────────────────────────────────────────────────


def _error_tool_msg(name: str, content: str = "GraphRecursionError: limit reached") -> SimpleNamespace:
    """Fake ToolMessage that looks like an error (status='error')."""
    return SimpleNamespace(type="tool", name=name, content=content, status="error")


def _ok_tool_msg(name: str, content: str = "ok result") -> SimpleNamespace:
    """Fake ToolMessage with no error status."""
    return SimpleNamespace(type="tool", name=name, content=content, status="success")


def _error_only_settings(**overrides) -> LoopDetectionSettings:
    """Settings with only tool_error_repeat enabled (clean isolation for these tests)."""
    return LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=True,
        **overrides,
    )


def test_tool_error_repeat_warns_then_critical_exits() -> None:
    """Consecutive errors from the same tool trigger warn then critical exit."""
    mw = LoopDetectionMiddleware(_error_only_settings())

    # warn_threshold=3: third error → HumanMessage warning
    warn_msgs = [_error_tool_msg("task")] * 3
    warn_result = mw.before_model(_make_state(warn_msgs), _dummy_runtime())
    assert warn_result is not None
    injected = warn_result.get("messages", [])
    assert len(injected) == 1
    assert injected[0].type == "human"
    assert "task" in injected[0].content

    # critical_threshold=5: fifth consecutive error → jump_to="end"
    crit_msgs = [_error_tool_msg("task")] * 5
    crit_result = mw.before_model(_make_state(crit_msgs), _dummy_runtime())
    assert crit_result is not None
    assert crit_result.get("jump_to") == "end"
    ai_msgs = crit_result.get("messages", [])
    assert ai_msgs[0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP


def test_tool_error_repeat_ignores_successful_calls() -> None:
    """Successful tool calls (no error status) should not increment the error counter."""
    mw = LoopDetectionMiddleware(_error_only_settings())

    # 5 successful calls followed by 0 errors — should NOT trigger
    msgs = [_ok_tool_msg("task")] * 5
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None


def test_tool_error_repeat_disabled_setting_skips_detector() -> None:
    """When tool_error_repeat=False the detector must not fire even at critical count."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
    )
    mw = LoopDetectionMiddleware(settings)

    msgs = [_error_tool_msg("task")] * 10
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None


def test_tool_error_repeat_args_independent() -> None:
    """Regression: same tool name, different args, all error — generic_repeat misses it,
    tool_error_repeat must catch it (the mock_slack retry-storm pattern)."""
    # Enable BOTH generic_repeat and tool_error_repeat so the regression is exercised.
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=True,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=True,
    )
    mw = LoopDetectionMiddleware(settings)

    # LLM slightly rewrites the prompt each retry — different args, same tool, all errors.
    # generic_repeat uses _hash_args so it won't fire (different hashes).
    # tool_error_repeat must still detect 5 consecutive errors.
    error_msgs = [
        SimpleNamespace(
            type="tool",
            name="task",
            content=f"GraphRecursionError: limit reached (attempt {i})",
            status="error",
        )
        for i in range(5)
    ]
    result = mw.before_model(_make_state(error_msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    ai_msgs = result.get("messages", [])
    assert ai_msgs[0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP


# ── tool error repeats ──────────────────────────────────────────────────────


def test_tool_error_repeat_ignores_interleaved_other_tools() -> None:
    """Calls to other tools between retries of the failing tool must NOT reset
    the error count.  This is the real-world pattern: the LLM calls MCP tools
    successfully between failed ``task`` retries."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=True,
    )
    mw = LoopDetectionMiddleware(settings)

    # Pattern: task-err, mcp-ok, task-err, mcp-ok, task-err → 3 task errors
    msgs = [
        _error_tool_msg("task"),
        _ok_tool_msg("montecarlo_query"),
        _error_tool_msg("task"),
        _ok_tool_msg("montecarlo_query"),
        _error_tool_msg("task"),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None, "warn_threshold=3 should fire despite interleaved OK tools"
    assert "messages" in result
    assert "loop_detection:tool_error_repeat" in result["messages"][0].content


def test_tool_error_repeat_same_tool_success_resets_despite_interleaving() -> None:
    """A successful call of the *same* tool resets the error count, even when
    other tools are interleaved."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=True,
    )
    mw = LoopDetectionMiddleware(settings)

    # Pattern: task-err, task-err, task-ok(reset!), mcp-ok, task-err, mcp-ok, task-err
    msgs = [
        _error_tool_msg("task"),
        _error_tool_msg("task"),
        _ok_tool_msg("task"),
        _ok_tool_msg("montecarlo_query"),
        _error_tool_msg("task"),
        _ok_tool_msg("montecarlo_query"),
        _error_tool_msg("task"),
    ]
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is None, "task-ok should reset chain; only 2 errors after reset (< warn=3)"


# ── on_critical modes ─────────────────────────────────────────────────────────


def test_on_critical_terminate_default() -> None:
    mw = LoopDetectionMiddleware(_empty_only_settings())
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    assert result["messages"][0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP


def test_on_critical_synthesize_injects_prompt() -> None:
    settings = _empty_only_settings(on_critical="synthesize")
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    content = result["messages"][0].content
    assert "loop_detection:synthesize" in content
    assert "Stop calling tools" in content
    assert result["loop_detection_synthesis_requested"] is True


def test_on_critical_synthesize_after_model_exits() -> None:
    settings = _empty_only_settings(on_critical="synthesize")
    mw = LoopDetectionMiddleware(settings)
    state = _make_state([])
    state["loop_detection_synthesis_requested"] = True
    result = mw.after_model(state, _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    assert result["loop_detection_synthesis_requested"] is False


def test_on_critical_synthesize_only_once() -> None:
    """Even if `synthesis_requested` were somehow cleared, the critical hit also latches
    `run_blocked` — the guard `before_model` actually re-checks — so a second call with
    the same still-critical messages does not re-trigger."""
    settings = _empty_only_settings(on_critical="synthesize")
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    first = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert first is not None
    assert first["loop_detection_run_blocked"] is True
    # `messages` uses LangGraph's `add_messages` append reducer in the real graph — merge
    # it that way here too rather than letting `first["messages"]` clobber `msgs`.
    non_message_updates = {k: v for k, v in first.items() if k != "messages"}
    second_state = _make_state([*msgs, *first.get("messages", [])])
    second_state.update(non_message_updates)
    second_state["loop_detection_synthesis_requested"] = False
    second = mw.before_model(second_state, _dummy_runtime())
    assert second is None


@pytest.mark.asyncio
async def test_on_critical_reflect_invokes_model() -> None:
    class _FakeModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(content="Partial findings from reflection.")

    settings = _empty_only_settings(on_critical="reflect")
    mw = LoopDetectionMiddleware(settings, reflection_model=_FakeModel())
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = await mw.abefore_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    assert "Partial findings" in result["messages"][0].content


@pytest.mark.asyncio
async def test_on_critical_reflect_fallback_on_error() -> None:
    class _FailModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            raise RuntimeError("reflection failed")

    settings = _empty_only_settings(on_critical="reflect")
    mw = LoopDetectionMiddleware(settings, reflection_model=_FailModel())
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = await mw.abefore_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    closing = result["messages"][0]
    assert closing.content == ""
    assert stop_from_message(closing).detector == "empty_tool_output"


def test_per_detector_on_critical_overrides_global() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "on_critical": "terminate",
            "detectors": {
                "empty_tool_output": {"on_critical": "synthesize", "critical_threshold": 5},
            },
        },
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_critical == "terminate"
    assert s.on_critical_for("empty_tool_output") == "synthesize"
    assert s.on_critical_for("generic_repeat") == "terminate"


def test_per_detector_invalid_on_critical_is_an_error() -> None:
    with pytest.raises(ValueError, match="on_critical"):
        resolve_loop_detection_settings(
            project_loop_detection={
                "enabled": True,
                "detectors": {"empty_tool_output": {"on_critical": "not_a_mode"}},
            },
            agent_loop_detection=None,
        )


def test_per_detector_blank_on_warning_inherits_global() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "on_warning": "synthesize",
            "detectors": {
                "empty_tool_output": {"on_warning": "  ", "critical_threshold": 5},
            },
        },
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_warning == "synthesize"
    assert s.on_warning_for("empty_tool_output") == "synthesize"


def test_per_detector_on_critical_synthesize_at_runtime() -> None:
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=4,
        critical_threshold=7,
        on_critical="terminate",
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
        detector_thresholds={
            "empty_tool_output": PerDetectorSettings(critical_threshold=5, on_critical="synthesize"),
        },
    )
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 5
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert "loop_detection:synthesize" in result["messages"][0].content


def test_resolve_on_critical_from_yaml() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "on_critical": "synthesize"},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_critical == "synthesize"


def test_resolve_invalid_on_critical_is_an_error() -> None:
    with pytest.raises(ValueError, match="on_critical"):
        resolve_loop_detection_settings(
            project_loop_detection={"enabled": True, "on_critical": "invalid_mode"},
            agent_loop_detection=None,
        )


def test_warn_never_triggers_synthesize() -> None:
    mw = LoopDetectionMiddleware(_empty_only_settings(on_critical="synthesize"))
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert "loop_detection:empty_tool_output" in result["messages"][0].content
    assert result["loop_detection_synthesis_requested"] is False


# ── on_warning modes ──────────────────────────────────────────────────────────


def test_on_warning_synthesize_at_warn_threshold() -> None:
    settings = _empty_only_settings(on_warning="synthesize", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    content = result["messages"][0].content
    assert "loop_detection:synthesize" in content
    assert "resume tool calls" in content
    assert "Stop calling tools" not in content
    assert "Stop retrying" not in content
    assert result["loop_detection_synthesis_requested"] is True
    assert result["loop_detection_run_blocked"] is False


def test_on_warning_synthesize_uses_advise_reason() -> None:
    settings = _empty_only_settings(on_warning="synthesize", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    msg = result["messages"][0]
    content = msg.content
    assert "try a different path" in content
    assert "Summarise partial findings" not in content
    assert "[loop_detection:warn:synthesize:" not in content
    assert msg.additional_kwargs.get("abt_loop_detection_dedup", "").startswith("[loop_detection:warn:synthesize:")


def test_on_warning_synthesize_after_model_continues() -> None:
    settings = _empty_only_settings(on_warning="synthesize", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings)
    state = _make_state([])
    state["loop_detection_synthesis_requested"] = True
    state["loop_detection_synthesis_exits_run"] = False
    result = mw.after_model(state, _dummy_runtime())
    # The turn continues (no jump_to/messages) but the cleared flag must still be
    # persisted, or the next before_model call would wrongly see synthesis as pending.
    assert result is not None
    assert "jump_to" not in result
    assert "messages" not in result
    assert result["loop_detection_synthesis_requested"] is False


def test_on_warning_synthesize_dedup_skips_repeat_injection() -> None:
    settings = _empty_only_settings(on_warning="synthesize", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result1 = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result1 is not None
    warn_msg = result1["messages"][0]
    msgs_with_warn = [*msgs, warn_msg, _empty_tool_msg("git_exec", "")]
    result2 = mw.before_model(_make_state(msgs_with_warn), _dummy_runtime())
    assert result2 is None or "jump_to" not in (result2 or {})


def test_on_warning_reflect_sync_falls_back_to_advise() -> None:
    settings = _empty_only_settings(on_warning="reflect", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings, reflection_model=object())
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert "loop_detection:empty_tool_output" in result["messages"][0].content


@pytest.mark.asyncio
async def test_on_warning_reflect_failure_falls_back_to_advise() -> None:
    class _FailModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            raise RuntimeError("reflection failed")

    settings = _empty_only_settings(on_warning="reflect", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings, reflection_model=_FailModel())
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = await mw.abefore_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert result["loop_detection_run_blocked"] is False
    assert "loop_detection:empty_tool_output" in result["messages"][0].content


def test_on_warning_terminate_exits_at_warn() -> None:
    settings = _empty_only_settings(on_warning="terminate", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings)
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = mw.before_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") == "end"
    assert result["messages"][0].additional_kwargs.get(ABT_RUN_WARNING_KEY) == ABT_RUN_WARNING_LOOP


@pytest.mark.asyncio
async def test_on_warning_reflect_invokes_model_and_continues() -> None:
    captured: list[list[Any]] = []

    class _FakeModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            captured.append(messages)
            return SimpleNamespace(content="Early reflection summary.")

    settings = _empty_only_settings(on_warning="reflect", on_critical="terminate")
    mw = LoopDetectionMiddleware(settings, reflection_model=_FakeModel())
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = await mw.abefore_model(_make_state(msgs), _dummy_runtime())
    assert result is not None
    assert result.get("jump_to") is None
    assert "Early reflection summary" in result["messages"][0].content
    assert captured
    system = str(captured[0][0].content)
    user = str(captured[0][1].content)
    assert "continue after your response" in system
    assert "warning threshold" in user
    assert "try a different path" in user


def test_per_detector_on_warning_overrides_global() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={
            "enabled": True,
            "on_warning": "advise",
            "on_critical": "terminate",
            "detectors": {
                "empty_tool_output": {"on_warning": "synthesize", "critical_threshold": 7},
            },
        },
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_warning == "advise"
    assert s.on_warning_for("empty_tool_output") == "synthesize"
    assert s.on_warning_for("generic_repeat") == "advise"


def test_advise_dedup_uses_metadata_not_content_prefix() -> None:
    """Advise dedup must not depend on reason text starting with the tool signature."""
    from abt.infra.llm.loop_detection_handlers import (
        LOOP_DETECTION_DEDUP_KEY,
        advise_dedup_key,
        advise_message,
        resolve_threshold_hit,
    )

    dedup_key = advise_dedup_key("generic_repeat", "grep")
    reason = "Repeated tool use detected — consider changing approach."
    prior = SimpleNamespace(
        type="human",
        content=advise_message("generic_repeat", reason),
        additional_kwargs={LOOP_DETECTION_DEDUP_KEY: dedup_key},
    )
    msgs = [_ai_msg([{"name": "grep", "args": {"q": "foo"}}])] * 3 + [prior]
    hit = resolve_threshold_hit(
        level="warn",
        detector="generic_repeat",
        advise_reason=reason,
        mode="advise",
        dedup_signature="grep",
        messages=msgs,
    )
    assert hit is None


def test_sync_before_model_skips_reflection_model_init() -> None:
    from abt.infra.llm.loop_detection import LoopDetectionMiddleware

    calls = {"n": 0}

    def _factory() -> str:
        calls["n"] += 1
        return "reflection-model"

    mw = LoopDetectionMiddleware(_empty_only_settings(on_critical="reflect"), reflection_model_factory=_factory)
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    state = _make_state(msgs)

    assert mw.before_model(state, _dummy_runtime()) is not None
    assert calls["n"] == 0


def test_resolve_reflection_model_not_called_for_non_reflect_hit() -> None:
    from abt.infra.llm.loop_detection import LoopDetectionMiddleware

    calls = {"n": 0}

    def _factory() -> str:
        calls["n"] += 1
        return "reflection-model"

    mw = LoopDetectionMiddleware(
        _empty_only_settings(on_warning="synthesize"),
        reflection_model_factory=_factory,
    )
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    state = _make_state(msgs)

    assert mw.before_model(state, _dummy_runtime()) is not None
    assert calls["n"] == 0


def test_resolve_reflection_model_caches_init_failure() -> None:
    from abt.infra.llm.loop_detection import LoopDetectionMiddleware

    calls = {"n": 0}

    def _failing_factory() -> None:
        calls["n"] += 1
        raise RuntimeError("no creds")

    mw = LoopDetectionMiddleware(_empty_only_settings(on_critical="reflect"), reflection_model_factory=_failing_factory)
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    state = _make_state(msgs)

    async def _twice() -> None:
        await mw.abefore_model(state, _dummy_runtime())
        await mw.abefore_model(state, _dummy_runtime())

    import asyncio

    asyncio.run(_twice())
    assert calls["n"] == 1


def test_resolve_on_warning_from_yaml() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "on_warning": "synthesize"},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.on_warning == "synthesize"


def test_same_tool_repeat_skips_diverse_args_fanout() -> None:
    """When all consecutive calls have unique args, it's fan-out — not a loop."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=5,
        critical_threshold=8,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=True,
    )
    msgs: list[Any] = []
    for i in range(5):
        msgs.append(_ai_msg([{"name": "git_exec", "args": {"command": f"git log --oneline -{i}"}}]))
        msgs.append(_tool_msg("git_exec", f"out-{i}"))
    hit = DetectorEngine(settings).pick_hit(msgs)
    assert hit is None


def test_same_tool_repeat_fires_on_duplicate_args() -> None:
    """When consecutive calls have repeating args, it IS a stuck loop."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=5,
        critical_threshold=8,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=True,
    )
    msgs: list[Any] = []
    for i in range(5):
        msgs.append(_ai_msg([{"name": "git_exec", "args": {"command": "git status"}}]))
        msgs.append(_tool_msg("git_exec", f"out-{i}"))
    hit = DetectorEngine(settings).pick_hit(msgs)
    assert hit is not None
    assert hit.detector == "same_tool_repeat"
    assert hit.level == "warn"
    assert hit.tool == "git_exec"


def test_same_tool_repeat_any_args_disabled_by_default() -> None:
    """Opt-in detector: off unless explicitly enabled, even with a runaway varied-args tail."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=False,
    )
    msgs: list[Any] = []
    for i in range(10):
        msgs.append(_ai_msg([{"name": "search", "args": {"query": f"q{i}"}}]))
        msgs.append(_tool_msg("search", f"out-{i}"))
    hit = DetectorEngine(settings).pick_hit(msgs)
    assert hit is None


def test_same_tool_repeat_any_args_fires_on_varied_args_when_enabled() -> None:
    """When enabled, catches what same_tool_repeat's fan-out exemption misses."""
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=False,
        same_tool_repeat_any_args=True,
    )
    msgs: list[Any] = []
    for i in range(5):
        msgs.append(_ai_msg([{"name": "search", "args": {"query": f"q{i}"}}]))
        msgs.append(_tool_msg("search", f"out-{i}"))
    hit = DetectorEngine(settings).pick_hit(msgs)
    assert hit is not None
    assert hit.detector == "same_tool_repeat_any_args"
    assert hit.tool == "search"


def test_thread_chars_fires_when_threshold_exceeded() -> None:
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=5,
        critical_threshold=10,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=False,
        thread_chars_threshold=100,
    )
    msgs = [_human_msg("x" * 120)]
    hit = DetectorEngine(settings).pick_hit(msgs)
    assert hit is not None
    assert hit.detector == "thread_chars"
    assert hit.level == "warn"


def _thread_chars_only(threshold: int) -> LoopDetectionSettings:
    return LoopDetectionSettings(
        enabled=True,
        warn_threshold=5,
        critical_threshold=10,
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=False,
        same_tool_repeat=False,
        thread_chars_threshold=threshold,
    )


@pytest.mark.parametrize(
    "block",
    [
        {"type": "image", "base64": "A" * 5000, "mime_type": "image/png"},
        {"type": "file", "base64": "A" * 5000, "mime_type": "application/pdf"},
        {"type": "document", "source": {"type": "base64", "data": "A" * 5000}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 5000}},
        {"type": "media", "base64": "A" * 5000, "mime_type": "image/png"},
    ],
)
def test_thread_chars_does_not_count_binary_blocks(block: dict[str, Any]) -> None:
    msgs = [_human_msg([{"type": "text", "text": "short question"}, block, block])]
    assert DetectorEngine(_thread_chars_only(100)).pick_hit(msgs) is None


def test_thread_chars_still_counts_text_parts_of_a_multimodal_message() -> None:
    image = {"type": "image", "base64": "A" * 5000, "mime_type": "image/png"}
    msgs = [_human_msg([{"type": "text", "text": "x" * 120}, image])]
    hit = DetectorEngine(_thread_chars_only(100)).pick_hit(msgs)
    assert hit is not None
    assert hit.detector == "thread_chars"


def test_resolve_thread_chars_threshold_from_yaml() -> None:
    s = resolve_loop_detection_settings(
        project_loop_detection={"enabled": True, "thread_chars_threshold": 150000},
        agent_loop_detection=None,
    )
    assert s is not None
    assert s.thread_chars_threshold == 150000
    checks = DetectorEngine(s).detector_checks_with_flags()
    assert any(fn.__name__ == "_check_thread_chars" for _, fn in checks)
