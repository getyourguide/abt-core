"""Unit tests for singular test runners."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.contracts.types import RunResult
from abt.output.sink import NullRunOutputSink
from abt.testing.models import AssertionResult
from abt.testing.singular.comparison import ComparisonTestRunner
from abt.testing.singular.conversation import ConversationTestRunner


@pytest.mark.asyncio
async def test_comparison_runner_runs_each_arm(tmp_path: Path) -> None:
    runner = ComparisonTestRunner()
    raw = {
        "comparison": {
            "name": "cmp",
            "prompt": "hello",
            "agents": [{"agent": "a1"}, {"agent": "a2"}],
            "says": ["best"],
        }
    }
    spec = runner.parse(raw, tmp_path / "cmp.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(side_effect=[RunResult(ok=True, text="r1"), RunResult(ok=True, text="r2")])
    with patch(
        "abt.testing.singular.comparison.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="says", passed=True, reason="ok")],
    ):
        rows = await runner.run(spec, factory=factory)
    assert len(rows) == 2
    assert rows[0].agent == "a1"
    assert rows[1].agent == "a2"
    for call in factory.run_by_name.await_args_list:
        assert isinstance(call.kwargs.get("output_sink"), NullRunOutputSink)


@pytest.mark.asyncio
async def test_comparison_runner_forwards_arm_model_id_and_temperature(tmp_path: Path) -> None:
    runner = ComparisonTestRunner()
    raw = {
        "comparison": {
            "name": "cmp",
            "prompt": "hello",
            "agents": [
                {"agent": "a1", "model_id": " gpt-4o ", "temperature": 0.05},
                {"agent": "a2"},
            ],
            "says": ["best"],
        }
    }
    spec = runner.parse(raw, tmp_path / "cmp.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(side_effect=[RunResult(ok=True, text="r1"), RunResult(ok=True, text="r2")])
    with patch(
        "abt.testing.singular.comparison.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="says", passed=True, reason="ok")],
    ):
        await runner.run(spec, factory=factory)
    k0 = factory.run_by_name.await_args_list[0].kwargs
    assert k0["model_id"] == "gpt-4o"
    assert k0["temperature"] == pytest.approx(0.05)
    k1 = factory.run_by_name.await_args_list[1].kwargs
    assert "model_id" not in k1
    assert "temperature" not in k1


@pytest.mark.asyncio
async def test_comparison_runner_fail_fast_stops_after_first_arm_failure(tmp_path: Path) -> None:
    runner = ComparisonTestRunner()
    raw = {
        "comparison": {
            "name": "cmp",
            "prompt": "hello",
            "agents": [{"agent": "a1"}, {"agent": "a2"}, {"agent": "a3"}],
            "says": ["best"],
        }
    }
    spec = runner.parse(raw, tmp_path / "cmp.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(
        side_effect=[
            RunResult(ok=False, error="boom", text=""),
            RunResult(ok=True, text="never"),
        ]
    )
    with patch(
        "abt.testing.singular.comparison.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="says", passed=True, reason="ok")],
    ):
        rows = await runner.run(spec, factory=factory, fail_fast=True)
    assert len(rows) == 1
    assert rows[0].passed is False
    factory.run_by_name.assert_awaited_once()


@pytest.mark.asyncio
async def test_comparison_runner_without_fail_fast_runs_all_arms_when_one_fails(tmp_path: Path) -> None:
    runner = ComparisonTestRunner()
    raw = {
        "comparison": {
            "name": "cmp",
            "prompt": "hello",
            "agents": [{"agent": "a1"}, {"agent": "a2"}, {"agent": "a3"}],
            "says": ["best"],
        }
    }
    spec = runner.parse(raw, tmp_path / "cmp.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(
        side_effect=[
            RunResult(ok=True, text="r1"),
            RunResult(ok=False, error="mid", text=""),
            RunResult(ok=True, text="r3"),
        ]
    )
    with patch(
        "abt.testing.singular.comparison.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="says", passed=True, reason="ok")],
    ):
        rows = await runner.run(spec, factory=factory, fail_fast=False)
    assert len(rows) == 3
    assert rows[0].passed is True
    assert rows[1].passed is False
    assert rows[2].passed is True
    assert factory.run_by_name.await_count == 3


@pytest.mark.asyncio
async def test_comparison_runner_runs_arms_concurrently_when_not_fail_fast(tmp_path: Path) -> None:
    """Without ``fail_fast``, arms use ``asyncio.gather`` so overlapping work is visible."""
    runner = ComparisonTestRunner()
    raw = {
        "comparison": {
            "name": "cmp",
            "prompt": "hello",
            "agents": [{"agent": "a1"}, {"agent": "a2"}],
            "says": ["best"],
        }
    }
    spec = runner.parse(raw, tmp_path / "cmp.yaml")
    factory = MagicMock()

    depth = 0
    max_depth = 0
    lock = asyncio.Lock()

    async def _tracked_run(*_a, **_k):
        nonlocal depth, max_depth
        async with lock:
            depth += 1
            max_depth = max(max_depth, depth)
        await asyncio.sleep(0.06)
        async with lock:
            depth -= 1
        return RunResult(ok=True, text="ok")

    factory.run_by_name = AsyncMock(side_effect=_tracked_run)
    with patch(
        "abt.testing.singular.comparison.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="says", passed=True, reason="ok")],
    ):
        await runner.run(spec, factory=factory, fail_fast=False)

    assert max_depth == 2, "both arms should overlap while sleeping"


@pytest.mark.asyncio
async def test_conversation_runner_emits_one_row_per_turn(tmp_path: Path) -> None:
    runner = ConversationTestRunner()
    raw = {
        "conversation": {
            "name": "conv",
            "agent": "a1",
            "turns": [
                {"prompt": "p1", "contains": ["ok"]},
                {"prompt": "p2", "contains": ["ok"]},
            ],
        }
    }
    spec = runner.parse(raw, tmp_path / "conv.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(side_effect=[RunResult(ok=True, text="ok"), RunResult(ok=True, text="ok")])
    with patch(
        "abt.testing.singular.conversation.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="contains", passed=True, reason="ok")],
    ):
        rows = await runner.run(spec, factory=factory)
    assert len(rows) == 2
    assert rows[0].test_name == "conv::turn_1"
    assert rows[1].test_name == "conv::turn_2"
    # Turn 2 should have received the accumulated turn-1 exchange as thread_context
    second_call_kwargs = factory.run_by_name.await_args_list[1].kwargs
    ctx = second_call_kwargs.get("thread_context", "")
    assert "User: p1" in ctx
    assert "Assistant: ok" in ctx


@pytest.mark.asyncio
async def test_conversation_runner_initial_context_included_in_first_turn(tmp_path: Path) -> None:
    runner = ConversationTestRunner()
    raw = {
        "conversation": {
            "name": "conv",
            "agent": "a1",
            "context": "Background: be helpful.",
            "turns": [
                {"prompt": "hi", "contains": ["ok"]},
            ],
        }
    }
    spec = runner.parse(raw, tmp_path / "conv.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(return_value=RunResult(ok=True, text="ok"))
    with patch(
        "abt.testing.singular.conversation.evaluate_checks",
        new_callable=AsyncMock,
        return_value=[AssertionResult(type="contains", passed=True, reason="ok")],
    ):
        await runner.run(spec, factory=factory)
    first_call_kwargs = factory.run_by_name.await_args_list[0].kwargs
    assert "Background: be helpful." in (first_call_kwargs.get("thread_context") or "")


@pytest.mark.asyncio
async def test_conversation_judge_sees_earlier_turns(tmp_path: Path) -> None:
    runner = ConversationTestRunner()
    raw = {
        "conversation": {
            "name": "conv",
            "agent": "a1",
            "turns": [{"prompt": "I'm Ana", "contains": ["hi"]}, {"prompt": "my name?", "says": ["uses the name"]}],
        }
    }
    spec = runner.parse(raw, tmp_path / "conv.yaml")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(side_effect=[RunResult(ok=True, text="hi"), RunResult(ok=True, text="Ana")])
    check = AsyncMock(return_value=[(True, "")])
    with (
        patch("abt.evaluation.judge.Judge.check", check),
        patch("abt.evaluation.judge.Judge.model_label", return_value="m"),
    ):
        rows = await runner.run(spec, factory=factory)
    assert all(r.passed for r in rows)
    assert "User: I'm Ana\nAssistant: hi" in check.await_args.kwargs["case_input"]
