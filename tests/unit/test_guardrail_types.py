"""Tests for guardrail telemetry types."""

from __future__ import annotations

import pytest

from abt.contracts.types import FrozenRunGuardrailSummary, LoopDetectionEvent, RunGuardrailSummary, RunResult


def test_run_guardrail_summary_defaults_empty() -> None:
    summary = RunGuardrailSummary()
    assert summary.is_empty()
    assert summary.model_calls == 0
    assert summary.loop_events == []


def test_run_guardrail_summary_record_loop_event() -> None:
    summary = RunGuardrailSummary()
    summary.record_loop_event(detector="same_tool_repeat", level="warn", tool="git_exec")
    assert not summary.is_empty()
    assert len(summary.loop_events) == 1
    assert summary.loop_events[0] == LoopDetectionEvent(
        detector="same_tool_repeat",
        level="warn",
        tool="git_exec",
    )


def test_run_guardrail_summary_freeze_is_immutable_snapshot() -> None:
    summary = RunGuardrailSummary(model_calls=3)
    summary.record_loop_event(detector="generic_repeat", level="critical")
    frozen = summary.freeze()
    summary.model_calls = 99
    summary.loop_events.clear()
    assert frozen.model_calls == 3
    assert len(frozen.loop_events) == 1
    assert isinstance(frozen, FrozenRunGuardrailSummary)
    with pytest.raises(AttributeError):
        frozen.model_calls = 1  # type: ignore[misc]


def test_run_result_guardrails_optional() -> None:
    result = RunResult(ok=True, text="done")
    assert result.guardrails is None

    summary = RunGuardrailSummary(middleware_warning="loop_detected")
    result_with = RunResult(ok=True, text="done", guardrails=summary.freeze())
    assert result_with.guardrails is not None
    assert result_with.guardrails.middleware_warning == "loop_detected"


def test_stream_run_state_has_guardrails_field() -> None:
    from abt.infra.stream_adapter import StreamRunState

    state = StreamRunState()
    assert state.guardrails.is_empty()
    state.guardrails.model_calls = 5
    assert state.guardrails.model_calls == 5
