"""Execute ``abt test`` suites against :class:`AgentBuildTool`.

The runner flattens every ``(suite, case)`` pair into a single work list, then
dispatches them through an :class:`asyncio.Semaphore`-bounded gather so suites
with many cases don't starve later suites. Concurrency is governed by the
global ``--threads`` budget (env: ``ABT_THREADS``, default 4) and can be
overridden per-subsystem via ``ABT_TEST_MAX_CONCURRENCY`` — both go through
:func:`abt.infra.concurrency.resolve_env_budget` so the global cap is always
honored.

Fail-fast semantics with parallelism: in-flight cases keep running (cancelling
an LLM call mid-stream can leave dangling HTTP traffic), but no new cases are
scheduled once the first failure is observed. Results are still returned in
deterministic suite/case order so ``print_report`` output stays stable.

Progress rendering goes through the shared
:class:`~abt.output.progress.SpanProgressView` primitive so ``abt test`` rows
look exactly like ``abt run`` rows (same spinner, same ``"running…"`` /
``"done in X"`` / ``"failed (reason)"`` wording, same ``✓`` finished glyph).
``progress=None`` is the silent / non-TTY case.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from abt.infra.concurrency import cap_by_threads_budget, resolve_env_budget
from abt.output.progress import SpanProgressView, _format_elapsed
from abt.output.sink import NullRunOutputSink
from abt.testing.checks import evaluate_checks
from abt.testing.loader import LoadedSingularTest
from abt.testing.models import AssertionResult, TestCase, TestCaseResult, TestSuite

if TYPE_CHECKING:
    from abt import AgentBuildTool
    from abt.project import ProjectConfig


_TEST_CONCURRENCY_ENV = "ABT_TEST_MAX_CONCURRENCY"


def _resolve_test_concurrency() -> int:
    """Max concurrent test cases, always clamped to the global ``--threads`` budget."""
    return resolve_env_budget(_TEST_CONCURRENCY_ENV)


def _case_key(suite_idx: int, case_idx: int, agent: str, case_name: str) -> str:
    """Build a per-case progress key that is unique across all suites and cases.

    ``agent::case_name`` alone can collide when multiple suites share the same
    agent or when duplicate case names appear within a suite (not validated by
    the loader).  Both ``suite_idx`` and ``case_idx`` are included so every row
    in :class:`~abt.output.progress.SpanProgressView` gets its own slot.
    """
    return f"{suite_idx}::{case_idx}::{agent}::{case_name}"


def _test_right_column(ok: bool, elapsed_s: float, reason: str) -> str:
    """Build the row's right-column text using ``RichProgressSink`` wording verbatim.

    - Pass: ``"done in 1.4s"``
    - Fail with reason: ``"failed (says \"asks for the table\" (it doesn't))"`` (truncated to 64 chars)
    - Fail without reason: ``"failed"``
    """
    if ok:
        return f"done in {_format_elapsed(elapsed_s)}"
    raw = (reason or "").strip()
    if raw:
        disp = raw[:61] + "…" if len(raw) > 64 else raw
        return f"failed ({disp})"
    return "failed"


async def _run_single_case(
    suite: TestSuite,
    case: TestCase,
    factory: AgentBuildTool,
    *,
    run_results_dir: Path | None,
    project_config: ProjectConfig | None,
    project_root: Path,
) -> TestCaseResult:
    """Execute *case* (honoring ``case.runs`` / ``pass_rate``) and return one result row."""
    sink = NullRunOutputSink()
    pass_count = 0
    first_result: TestCaseResult | None = None
    attempted_runs = 0
    run_error_seen: str | None = None
    first_failure = ""

    for idx in range(case.runs):
        run_result = await factory.run_by_name(
            suite.agent,
            case.prompt,
            thread_context=case.context,
            output_sink=sink,
            run_results_dir=run_results_dir,
            skip_handlers=True,
        )
        attempted_runs = idx + 1
        if not run_result.ok:
            row = TestCaseResult(
                agent=suite.agent,
                test_name=case.name,
                passed=False,
                assertions=[],
                run_error=run_result.error or "Agent run failed",
            )
        else:
            assertions = await evaluate_checks(
                run_result,
                case.checks,
                prompt=case.prompt,
                project_config=project_config,
                project_root=project_root,
                context=case.context,
            )
            row = TestCaseResult(
                agent=suite.agent,
                test_name=case.name,
                passed=all(a.passed for a in assertions),
                assertions=assertions,
            )
        if row.passed:
            pass_count += 1
        elif not first_failure:
            first_failure = _first_failure_reason(row)
        if first_result is None:
            first_result = row
        if row.run_error:
            run_error_seen = row.run_error
            break
        if attempted_runs >= case.runs:
            break

    assert first_result is not None  # case.runs >= 1 is enforced by the model

    if case.runs == 1:
        return first_result

    denom = float(attempted_runs) if attempted_runs else 1.0
    achieved = pass_count / denom
    required = case.pass_rate
    passed = run_error_seen is None and achieved >= required
    reason = f"agent run failed: {run_error_seen}" if run_error_seen else first_failure
    stability_assertion = AssertionResult(
        type="stability",
        passed=passed,
        reason=reason,
        label=f"passed {pass_count} of {attempted_runs} runs, needs {required:.0%}",
    )
    return TestCaseResult(
        agent=suite.agent,
        test_name=case.name,
        passed=passed,
        assertions=[stability_assertion],
        run_error=run_error_seen or "",
    )


def _first_failure_reason(row: TestCaseResult) -> str:
    if row.run_error:
        return row.run_error
    for a in row.assertions:
        if not a.passed:
            what = a.label or a.type
            return f"{what} ({a.reason})" if a.label and a.reason else (a.reason or what)
    return ""


async def run_test_suite(
    suite: TestSuite,
    factory: AgentBuildTool,
    *,
    run_results_dir: Path | None = None,
    project_config: ProjectConfig | None = None,
) -> list[TestCaseResult]:
    """Run every test case in *suite* sequentially."""
    results: list[TestCaseResult] = []
    for case in suite.tests:
        row = await _run_single_case(
            suite,
            case,
            factory,
            run_results_dir=run_results_dir,
            project_config=project_config,
            project_root=factory.context.project_root,
        )
        results.append(row)
    return results


async def run_all_suites(
    suites: list[TestSuite],
    factory: AgentBuildTool,
    *,
    run_results_dir: Path | None = None,
    project_config: ProjectConfig | None = None,
    fail_fast: bool = False,
    progress: SpanProgressView | None = None,
    max_concurrency: int | None = None,
) -> list[TestCaseResult]:
    """Run every ``(suite, case)`` pair with bounded concurrency.

    Cases execute in parallel up to :func:`_resolve_test_concurrency` (global
    ``--threads`` / ``ABT_THREADS``, capped by ``ABT_TEST_MAX_CONCURRENCY`` when
    set). ``fail_fast`` stops scheduling new cases after the first failure —
    already in-flight cases still complete to avoid orphaning LLM requests.
    Output order is always deterministic (suite order × case order in YAML).
    """
    # Explicit callers still honour the global ``ABT_THREADS`` cap so that
    # passing e.g. ``max_concurrency=999`` in unit tests cannot accidentally
    # blow past the process-wide budget.
    limit = cap_by_threads_budget(max_concurrency) if max_concurrency is not None else _resolve_test_concurrency()
    sem = asyncio.Semaphore(limit)
    abort = asyncio.Event()
    root = factory.context.project_root

    # (suite_idx, case_idx, suite, case) — case_idx is the index within the
    # suite's .tests list, guaranteeing uniqueness even when two cases share the
    # same name inside the same suite.
    units: list[tuple[int, int, TestSuite, TestCase]] = [
        (suite_idx, case_idx, suite, case)
        for suite_idx, suite in enumerate(suites)
        for case_idx, case in enumerate(suite.tests)
    ]
    if not units:
        return []

    total = len(units)
    counter = 0
    results: dict[tuple[int, int], TestCaseResult] = {}

    async def _worker(suite_idx: int, case_idx: int, suite: TestSuite, case: TestCase) -> None:
        nonlocal counter
        key = _case_key(suite_idx, case_idx, suite.agent, case.name)
        if fail_fast and abort.is_set():
            return
        async with sem:
            if fail_fast and abort.is_set():
                return
            counter += 1
            row_label = f"[{counter}/{total}] {suite.agent} · {case.name}"
            if progress is not None:
                progress.begin(key, row_label, right="running…")
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                row = await _run_single_case(
                    suite,
                    case,
                    factory,
                    run_results_dir=run_results_dir,
                    project_config=project_config,
                    project_root=root,
                )
            except Exception as exc:
                row = TestCaseResult(
                    agent=suite.agent,
                    test_name=case.name,
                    passed=False,
                    assertions=[],
                    run_error=f"runner crashed: {exc}",
                )
            elapsed = loop.time() - started
            results[(suite_idx, case_idx)] = row
            if progress is not None:
                progress.end(key, right=_test_right_column(row.passed, elapsed, _first_failure_reason(row)))
            if fail_fast and not row.passed:
                abort.set()

    await asyncio.gather(*(_worker(si, ci, s, c) for (si, ci, s, c) in units))

    ordered: list[TestCaseResult] = []
    for suite_idx, case_idx, _suite, _case in units:
        row = results.get((suite_idx, case_idx))
        if row is None:
            continue
        ordered.append(row)
        if fail_fast and not row.passed:
            break
    return ordered


async def run_singular_tests(
    singular_tests: list[LoadedSingularTest],
    factory: AgentBuildTool,
    *,
    run_results_dir: Path | None = None,
    project_config: ProjectConfig | None = None,
    fail_fast: bool = False,
    progress: SpanProgressView | None = None,
) -> list[TestCaseResult]:
    """Run singular test specs through their corresponding runners.

    Singular runners own their own internal structure (conversation turns,
    comparison arms) so we don't parallelise *inside* a spec — we parallelise
    *across* specs with the same global budget as suite cases.
    """
    limit = max(1, _resolve_test_concurrency())
    sem = asyncio.Semaphore(limit)
    abort = asyncio.Event()

    total = len(singular_tests)
    counter = 0
    results: dict[int, list[TestCaseResult]] = {}

    async def _worker(idx: int, item: LoadedSingularTest) -> None:
        nonlocal counter
        if fail_fast and abort.is_set():
            return
        async with sem:
            if fail_fast and abort.is_set():
                return
            name = getattr(item.spec, "name", None) or item.source_path.stem
            key = f"singular::{idx}::{name}"
            counter += 1
            row_label = f"[{counter}/{total}] {item.top_level_key}: {name}"
            if progress is not None:
                progress.begin(key, row_label, right="running…")
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                batch = await item.runner.run(
                    item.spec,
                    factory=factory,
                    run_results_dir=run_results_dir,
                    project_config=project_config,
                    fail_fast=fail_fast,
                    project_root=factory.context.project_root,
                )
            except Exception as exc:
                batch = [
                    TestCaseResult(
                        agent="(singular)",
                        test_name=name,
                        passed=False,
                        assertions=[],
                        run_error=f"runner crashed: {exc}",
                    )
                ]
            elapsed = loop.time() - started
            results[idx] = batch
            ok = all(r.passed for r in batch) if batch else True
            reason = next((_first_failure_reason(r) for r in batch if not r.passed), "")
            if progress is not None:
                progress.end(key, right=_test_right_column(ok, elapsed, reason))
            if fail_fast and not ok:
                abort.set()

    await asyncio.gather(*(_worker(i, item) for i, item in enumerate(singular_tests)))

    ordered: list[TestCaseResult] = []
    for idx in range(len(singular_tests)):
        batch = results.get(idx)
        if not batch:
            continue
        for row in batch:
            ordered.append(row)
            if fail_fast and not row.passed:
                return ordered
    return ordered
