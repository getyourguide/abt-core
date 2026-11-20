"""Tests for RunTimeoutMiddleware."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from abt.infra.llm.constants import ABT_RUN_WARNING_KEY, ABT_RUN_WARNING_TIMEOUT
from abt.infra.llm.run_timeout_middleware import RunTimeoutMiddleware


def _dummy_runtime() -> None:
    return None


def test_run_timeout_middleware_rejects_zero_grace() -> None:
    with pytest.raises(ValueError, match="graceful_timeout_seconds"):
        RunTimeoutMiddleware(graceful_timeout_seconds=0)


def test_run_timeout_middleware_rejects_non_finite_grace() -> None:
    with pytest.raises(ValueError, match="positive finite"):
        RunTimeoutMiddleware(graceful_timeout_seconds=float("nan"))


def test_before_model_starts_clock_and_returns_state_update() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=60.0)
    with patch("abt.infra.llm.run_timeout_middleware.time.time", return_value=1000.0):
        result = mw.before_model({"messages": []}, _dummy_runtime())
    assert result == {"run_timeout_started_at": 1000.0}


def test_before_model_is_a_pure_noop_once_clock_is_already_running() -> None:
    """Second call within the grace window: the clock is already in state, so there is
    nothing new to persist — this is what makes the hook safe to call from a fresh
    context/task copy every step (see module docstring)."""
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=60.0)
    state = {"messages": [], "run_timeout_started_at": 1000.0}
    with patch("abt.infra.llm.run_timeout_middleware.time.time", return_value=1005.0):
        assert mw.before_model(state, _dummy_runtime()) is None


def test_before_model_injects_synthesis_after_grace_deadline() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    state = {"messages": [], "run_timeout_started_at": 1000.0}
    with patch("abt.infra.llm.run_timeout_middleware.time.time", return_value=1011.0):
        result = mw.before_model(state, _dummy_runtime())
    assert result is not None
    assert len(result["messages"]) == 1
    assert "stop calling tools" in result["messages"][0].content.lower()
    assert result["run_timeout_synthesis_requested"] is True


def test_before_model_does_not_re_nudge_once_synthesis_already_requested() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    state = {
        "messages": [],
        "run_timeout_started_at": 1000.0,
        "run_timeout_synthesis_requested": True,
    }
    with patch("abt.infra.llm.run_timeout_middleware.time.time", return_value=2000.0):
        assert mw.before_model(state, _dummy_runtime()) is None


def test_after_model_jumps_to_end_with_timeout_marker() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    state = {"messages": [], "run_timeout_synthesis_requested": True}
    result = mw.after_model(state, _dummy_runtime())
    assert result is not None
    assert result["jump_to"] == "end"
    marker = result["messages"][0]
    assert marker.additional_kwargs[ABT_RUN_WARNING_KEY] == ABT_RUN_WARNING_TIMEOUT


def test_after_model_is_noop_when_synthesis_was_never_requested() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    assert mw.after_model({"messages": []}, _dummy_runtime()) is None


@pytest.mark.asyncio
async def test_async_hooks_read_and_write_the_same_state_keys_as_sync() -> None:
    """Regression pin: a prior revision stored this state on a `ContextVar`-backed
    instance attribute, which LangGraph's Pregel executor does not propagate between
    separate hook invocations — `abefore_model`'s write was invisible to `aafter_model`
    on the very next step of the *same* run (confirmed by direct reproduction). Passing
    the update forward explicitly, as an ordinary dict merged through graph *state*,
    is what makes this survive real `.ainvoke()` execution."""
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=60.0)
    with patch("abt.infra.llm.run_timeout_middleware.time.time", return_value=1000.0):
        before_update = await mw.abefore_model({"messages": []}, _dummy_runtime())
    assert before_update == {"run_timeout_started_at": 1000.0}

    state_after_before_model = {"messages": [], **before_update}
    with patch("abt.infra.llm.run_timeout_middleware.time.time", return_value=1061.0):
        deadline_update = await mw.abefore_model(state_after_before_model, _dummy_runtime())
    assert deadline_update is not None
    assert deadline_update["run_timeout_synthesis_requested"] is True

    # `messages` uses LangGraph's `add_messages` append reducer in the real graph — merge
    # it that way here too rather than letting a later update's "messages" key clobber it.
    non_message_updates = {k: v for k, v in deadline_update.items() if k != "messages"}
    state_after_deadline = {
        **state_after_before_model,
        "messages": [*state_after_before_model["messages"], *deadline_update.get("messages", [])],
        **non_message_updates,
    }
    result = await mw.aafter_model(state_after_deadline, _dummy_runtime())
    assert result is not None
    assert result["jump_to"] == "end"


def test_before_agent_resets_stale_state_from_a_persisted_checkpoint() -> None:
    """abt attaches a real checkpointer (memory/sqlite/bedrock_agentcore) to every run by
    default, so graph state — unlike the ContextVar it replaced — CAN survive past a run:
    a long-lived thread's prior checkpoint may still carry a stale `run_timeout_started_at` and/or
    `run_timeout_synthesis_requested`. `before_agent` must wipe both on every fresh entry
    from START, or a brand new, unrelated turn on the same thread could inherit a
    already-tripped timeout, or a nonsensical elapsed-time comparison."""
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    stale_state = {
        "messages": [],
        "run_timeout_started_at": 999999999.0,  # from an earlier, already-completed turn
        "run_timeout_synthesis_requested": True,
    }
    assert mw.before_agent(stale_state, _dummy_runtime()) == {
        "run_timeout_started_at": None,
        "run_timeout_synthesis_requested": False,
    }


@pytest.mark.asyncio
async def test_abefore_agent_resets_stale_state_from_a_persisted_checkpoint() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    stale_state = {
        "messages": [],
        "run_timeout_started_at": 999999999.0,
        "run_timeout_synthesis_requested": True,
    }
    assert await mw.abefore_agent(stale_state, _dummy_runtime()) == {
        "run_timeout_started_at": None,
        "run_timeout_synthesis_requested": False,
    }
