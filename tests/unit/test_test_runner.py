"""Tests for abt.testing.runner."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel

from abt.contracts.types import RunResult
from abt.testing.loader import LoadedSingularTest
from abt.testing.models import AssertionResult, TestCase, TestSuite
from abt.testing.runner import run_all_suites, run_singular_tests, run_test_suite


def _factory() -> MagicMock:
    m = MagicMock()
    m.context.project_root = Path("/tmp/abt-test-runner-root")
    return m


@pytest.mark.asyncio
async def test_run_test_suite_agent_failure() -> None:
    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(
                name="t1",
                prompt="p",
                says=["c"],
            )
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(
        return_value=RunResult(ok=False, error="boom", text=""),
    )

    results = await run_test_suite(suite, factory)
    assert len(results) == 1
    assert results[0].passed is False
    assert "boom" in results[0].run_error
    factory.run_by_name.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_test_suite_judge_passes() -> None:
    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(
                name="t1",
                prompt="p",
                says=["c"],
            )
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(
        return_value=RunResult(ok=True, text="reply"),
    )
    fake_ar = AssertionResult(
        type="says",
        passed=True,
        reason="ok",
        judge_model_id="test-model",
    )

    with patch("abt.testing.runner.evaluate_checks", AsyncMock(return_value=[fake_ar])):
        results = await run_test_suite(suite, factory)

    assert len(results) == 1
    assert results[0].passed is True
    assert len(results[0].assertions) == 1


@pytest.mark.asyncio
async def test_run_test_suite_contains_assertion_no_llm() -> None:
    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(
                name="t1",
                prompt="p",
                contains=["hello"],
            )
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(
        return_value=RunResult(ok=True, text="well hello there"),
    )
    results = await run_test_suite(suite, factory)
    assert len(results) == 1
    assert results[0].passed is True
    assert results[0].assertions[0].type == "contains"


@pytest.mark.asyncio
async def test_run_all_suites_fail_fast_stops_after_first_failure() -> None:
    s1 = TestSuite(
        agent="a1",
        tests=[
            TestCase(
                name="t1",
                prompt="p",
                says=["c"],
            ),
            TestCase(
                name="t2",
                prompt="p2",
                says=["c"],
            ),
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(return_value=RunResult(ok=True, text="x"))
    fail_ar = AssertionResult(
        type="says",
        passed=False,
        reason="no",
        judge_model_id="",
    )

    with patch("abt.testing.runner.evaluate_checks", AsyncMock(return_value=[fail_ar])):
        results = await run_all_suites([s1], factory, fail_fast=True)

    assert len(results) == 1
    assert results[0].test_name == "t1"


@pytest.mark.asyncio
async def test_run_test_suite_stability_uses_runs_and_pass_rate() -> None:
    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(
                name="stable",
                prompt="p",
                runs=3,
                pass_rate=2 / 3,
                contains=["ok"],
            )
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(
        side_effect=[
            RunResult(ok=True, text="ok"),
            RunResult(ok=True, text="ok"),
            RunResult(ok=True, text="nope"),
        ]
    )
    rows = await run_test_suite(suite, factory)
    assert len(rows) == 1
    assert rows[0].passed is True
    assert rows[0].assertions[0].type == "stability"
    assert rows[0].assertions[0].label == "passed 2 of 3 runs, needs 67%"
    assert rows[0].assertions[0].reason == 'contains "ok" (not found)'


@pytest.mark.asyncio
async def test_run_test_suite_stability_agent_failure_uses_attempted_denominator() -> None:
    """Early agent failure: pass_rate uses completed attempts, not configured runs."""
    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(
                name="unstable",
                prompt="p",
                runs=5,
                pass_rate=0.99,
                contains=["ok"],
            )
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(
        side_effect=[
            RunResult(ok=True, text="ok"),
            RunResult(ok=False, error="rate limited", text=""),
        ]
    )
    rows = await run_test_suite(suite, factory)
    assert len(rows) == 1
    assert rows[0].passed is False
    assert rows[0].run_error == "rate limited"
    assert rows[0].assertions[0].label == "passed 1 of 2 runs, needs 99%"
    assert rows[0].assertions[0].reason == "agent run failed: rate limited"
    assert rows[0].assertions[0].passed is False


@pytest.mark.asyncio
async def test_run_singular_tests_forwards_project_root() -> None:
    class _Spec(BaseModel):
        x: int = 1

    seen: dict[str, object] = {}

    class _Runner:
        top_level_key = "k"

        async def run(
            self,
            spec: BaseModel,
            *,
            factory: MagicMock,
            run_results_dir: Path | None = None,
            project_config: object | None = None,
            fail_fast: bool = False,
            project_root: Path | None = None,
        ) -> list:
            seen["project_root"] = project_root
            return []

    item = LoadedSingularTest(
        top_level_key="k",
        spec=_Spec(),
        runner=_Runner(),
        source_path=Path("/tmp/singular.yaml"),
        related_agents=frozenset(),
    )
    factory = _factory()
    await run_singular_tests([item], factory)
    assert seen["project_root"] == factory.context.project_root


class _RecordingProgress:
    """SpanProgressView-shaped stub that captures every begin/end call for assertions.

    Mirrors :class:`abt.output.progress.SpanProgressView`'s ``begin`` / ``end`` /
    ``update_right`` / ``stop`` surface — ``end(key, right=...)`` encodes success
    via the right-column text (``"done in …"`` for pass, ``"failed…"`` for fail)
    exactly like the real view.
    """

    def __init__(self) -> None:
        self.events: list[tuple[str, str, bool]] = []
        self.active: set[str] = set()
        self.max_concurrent: int = 0

    def begin(self, key: str, label: str, *, right: str = "running…") -> None:
        del label, right
        self.active.add(key)
        self.max_concurrent = max(self.max_concurrent, len(self.active))
        self.events.append(("begin", key, True))

    def update_right(self, key: str, right: str) -> None:
        del key, right

    def end(self, key: str, *, right: str) -> None:
        self.active.discard(key)
        ok = right.startswith("done in")
        self.events.append(("end", key, ok))

    def stop(self, *, close_open_as: str | None = None) -> None:
        del close_open_as
        for key in list(self.active):
            self.active.discard(key)


@pytest.mark.asyncio
async def test_run_all_suites_reports_progress_per_case() -> None:
    """Progress reporter sees one begin + one end per case, preserving order in the final result."""
    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(name="t1", prompt="p1", contains=["ok"]),
            TestCase(name="t2", prompt="p2", contains=["ok"]),
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(return_value=RunResult(ok=True, text="ok"))
    progress = _RecordingProgress()

    results = await run_all_suites([suite], factory, progress=progress, max_concurrency=2)

    assert [r.test_name for r in results] == ["t1", "t2"]
    begins = [e for e in progress.events if e[0] == "begin"]
    ends = [e for e in progress.events if e[0] == "end"]
    assert len(begins) == 2
    assert len(ends) == 2
    assert {e[1] for e in ends} == {"0::0::a1::t1", "0::1::a1::t2"}
    assert all(e[2] is True for e in ends)


@pytest.mark.asyncio
async def test_run_all_suites_runs_cases_in_parallel() -> None:
    """With ``max_concurrency=2`` and two slow cases, both spinners should be active simultaneously."""
    import asyncio

    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(name="t1", prompt="p1", contains=["ok"]),
            TestCase(name="t2", prompt="p2", contains=["ok"]),
        ],
    )
    factory = _factory()

    async def _slow_run(*_a: object, **_k: object) -> RunResult:
        await asyncio.sleep(0.01)
        return RunResult(ok=True, text="ok")

    factory.run_by_name = AsyncMock(side_effect=_slow_run)
    progress = _RecordingProgress()

    await run_all_suites([suite], factory, progress=progress, max_concurrency=2)

    assert progress.max_concurrent == 2, (
        f"expected 2 concurrent cases with max_concurrency=2, saw {progress.max_concurrent}"
    )


@pytest.mark.asyncio
async def test_run_all_suites_serial_when_concurrency_one() -> None:
    """``max_concurrency=1`` restores pre-parallel single-case-at-a-time semantics."""
    import asyncio

    suite = TestSuite(
        agent="a1",
        tests=[
            TestCase(name="t1", prompt="p1", contains=["ok"]),
            TestCase(name="t2", prompt="p2", contains=["ok"]),
        ],
    )
    factory = _factory()

    async def _slow_run(*_a: object, **_k: object) -> RunResult:
        await asyncio.sleep(0.005)
        return RunResult(ok=True, text="ok")

    factory.run_by_name = AsyncMock(side_effect=_slow_run)
    progress = _RecordingProgress()

    await run_all_suites([suite], factory, progress=progress, max_concurrency=1)

    assert progress.max_concurrent == 1


@pytest.mark.asyncio
async def test_run_test_suite_grades_bench_checks() -> None:
    """``says`` / ``called`` / ``output`` on a test go through the benchmark checks (one judge call)."""
    suite = TestSuite(
        agent="triage",
        tests=[
            TestCase(
                name="vague_question",
                prompt="is the data broken?",
                says=["asks which table they mean", "is polite"],
                called=["lookup"],
                not_called=["create_ticket"],
                output={"route": "clarify"},
            )
        ],
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(
        return_value=RunResult(
            ok=True,
            text="Which table do you mean?",
            structured={"route": "escalate"},
            tools_used=("lookup",),
            agent_name="triage",
        )
    )
    judge = AsyncMock(return_value=[(True, ""), (False, "it is curt")])
    with patch("abt.evaluation.judge.Judge.check", judge), patch("abt.runtime_context.get_profile") as profile:
        profile.return_value.model_id = "judge-model"
        rows = await run_test_suite(suite, factory)

    judge.assert_awaited_once()
    assert judge.await_args.kwargs["statements"] == ["asks which table they mean", "is polite"]
    row = rows[0]
    assert row.passed is False
    failed = [(a.type, a.label, a.reason) for a in row.assertions if not a.passed]
    assert failed == [
        ("output", "route = 'clarify'", "got 'escalate'"),
        ("says", 'says "is polite"', "it is curt"),
    ]
    assert {a.type for a in row.assertions if a.passed} == {"called", "not_called", "says"}
    assert [a.judge_model_id for a in row.assertions if a.type == "says"] == ["judge-model", "judge-model"]


@pytest.mark.asyncio
async def test_called_checks_only_see_the_agents_own_calls() -> None:
    """Like ``abt bench``: a tool an upstream dependency called doesn't count for this agent."""
    upstream = RunResult(ok=True, tools_used=("upstream_tool",), agent_name="up")
    run = RunResult(
        ok=True,
        text="done",
        agent_name="a1",
        tools_used=("upstream_tool", "own_tool"),
        own_tools_used=("own_tool",),
        dep_results=(upstream,),
    )
    suite = TestSuite(
        agent="a1", tests=[TestCase(name="t", prompt="p", called=["own_tool"], not_called=["upstream_tool"])]
    )
    factory = _factory()
    factory.run_by_name = AsyncMock(return_value=run)
    [row] = await run_test_suite(suite, factory)
    assert row.passed, row.assertions
