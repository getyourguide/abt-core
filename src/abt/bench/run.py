"""``abt bench``: run benchmark cases on your checkout and its baseline, then compare."""

from __future__ import annotations

import asyncio
import itertools
import math
import os
import sys
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import AbstractAsyncContextManager, ExitStack, asynccontextmanager, redirect_stdout
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from rich.markup import escape

from abt.bench.baseline import (
    Baseline,
    GitState,
    baseline_worktree,
    changed_benchmark_names,
    git_state,
    resolve_baseline,
)
from abt.bench.changed import changed_paths, uses_changed_files
from abt.bench.checks import grade_run
from abt.bench.execute import Side, execute_case
from abt.bench.loader import missing_references, select_benchmarks, slug, workflow_node_kinds
from abt.bench.loader import validate_benchmark as _validate
from abt.bench.models import Benchmark
from abt.bench.report import BenchSummary, CaseRuns, SideResult, render_markdown, render_text, verdict_mark
from abt.bench.results import run_metadata, write_results
from abt.bench.stats import ALPHA, Z80, holm, t_critical
from abt.contracts.bench import current_benchmark_active, current_node_observer
from abt.evaluation.judge import Judge
from abt.exceptions import AbtError
from abt.infra.concurrency import resolve_env_budget
from abt.output.progress import SpanProgressView, create_span_progress_view

_CONCURRENCY_ENV = "ABT_BENCH_MAX_CONCURRENCY"
T = TypeVar("T")


@dataclass
class BenchOptions:
    project_root: Path
    select: str | None = None
    test_name: str | None = None
    against: str | None = None
    no_baseline: bool = False
    runs: int = 1
    profiles_dir: str | None = None
    target: str | None = None
    vars: dict[str, Any] | None = None
    output_md: str | None = None
    fail_on_regression: bool = False
    fail_on_quality_drop: float | None = None
    fail_on_token_increase: float | None = None
    export: str | None = None
    changed_only: bool = False


_MARK_STYLES = {"✓": "bold green", "✗": "bold red", "!": "bold yellow", "?": "bold yellow"}


def _print_report(text: str, mark: str) -> None:
    """Print the report with its first line (the verdict) coloured. rich drops the colour for pipes and NO_COLOR."""
    from rich.console import Console

    first, _, rest = text.partition("\n")
    console = Console(highlight=False, soft_wrap=True)
    console.print(first, style=_MARK_STYLES.get(mark), markup=False)
    console.print(rest + "\n", markup=False)


def _err(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


async def _compile_side(name: str, label: str, root: Path, opts: BenchOptions) -> Side:
    from abt.runner import AbtRunner

    kwargs: dict[str, Any] = {"profiles_dir": opts.profiles_dir, "target": opts.target, "vars": opts.vars}
    res = await AbtRunner(project_root=root, **kwargs).ainvoke(["compile"])
    if not res.success or res.result is None:
        raise AbtError(f"compile failed for {label}: {res.exception}", code="E_BENCH_COMPILE")
    manifest = res.result
    return Side(
        name=name,
        label=label,
        manifest=manifest,
        runner=AbtRunner(project_root=root, manifest=manifest, **kwargs),
    )


def _fresh_dir(parent: Path, name: str) -> Path:
    """``parent/name``, or ``name-2``, ``name-3``... when taken: benchmarks whose names slug alike
    (``foo bar``, ``foo-bar``) finish within the same second."""
    parent.mkdir(parents=True, exist_ok=True)
    for i in range(1, 1000):
        path = parent / (name if i == 1 else f"{name}-{i}")
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue
    raise AbtError(f"too many result folders named {name!r} under {parent}", code="E_BENCH_IO")


def _point_latest(results_dir: Path) -> None:
    latest = results_dir.parent / "latest"
    if latest.is_symlink() or latest.exists():
        latest.unlink()
    latest.symlink_to(results_dir.name)


def _check_stubs(bench: Benchmark, record: Any) -> None:
    """Fail closed when a stub name matched no tool (typo, renamed tool): that tool would run live."""
    if not record.ok:
        return  # a failed run may not have built every agent; nothing to conclude
    unmatched = sorted(set(bench.stub_tools) - record.stubs_installed)
    if unmatched:
        raise AbtError(
            f"benchmark '{bench.name}': stub_tools {', '.join(unmatched)} matched no tool in workflow "
            f"'{bench.workflow}' (typo or renamed tool?). The other runs were stopped.",
            code="E_BENCH_INVALID",
        )


async def _all(coros: list[Coroutine[Any, Any, T]]) -> list[T]:
    """Run *coros* together; the first failure cancels the rest and is raised as is (not as a group)."""
    try:
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(c) for c in coros]
    except BaseExceptionGroup as group:
        raise group.exceptions[0] from None
    return [t.result() for t in tasks]


async def _run_side(
    side: Side,
    bench: Benchmark,
    repetition: int,
    judge: Judge,
    progress: _Progress,
    sem: asyncio.Semaphore,
    *,
    project_root: Path | None = None,
) -> SideResult:
    """Every case of *bench* once on *side*: one repetition of the ``--runs`` loop."""
    cases = {c.name: CaseRuns() for c in bench.cases}

    async def one(case_index: int) -> tuple[str, Any, Any]:
        case = bench.cases[case_index]
        async with sem:
            progress.started()
            run = next(_run_ids)
            observer_token = current_node_observer.set(
                lambda node, running: progress.node(run, case.name, node, running)
            )
            try:
                record = await execute_case(side, bench, case)
            finally:
                current_node_observer.reset(observer_token)
                progress.forget(run)  # a cancelled run never reports its nodes ending
            checks = await grade_run(record, case, judge, project_root=project_root)
        # A provider error isn't a failure: the report leaves those runs out.
        progress.finished(failed=not record.infra_error and not all(c.passed for c in checks))
        return case.name, record, checks

    # With stub_tools, one run first: if a name matched no tool, stop before the rest run with it live.
    first = []
    if bench.stub_tools and repetition == 0:
        first = [await one(0)]
        _check_stubs(bench, first[0][1])
    rest = [one(ci) for ci in range(len(bench.cases)) if not (first and ci == 0)]
    for name, record, checks in [*first, *await _all(rest)]:
        cases[name].records.append(record)
        cases[name].checks.append(checks)
    return SideResult(name=side.name, ref=side.label, cases=cases)


def _merge(into: SideResult, part: SideResult) -> None:
    for name, runs in part.cases.items():
        into.cases[name].records.extend(runs.records)
        into.cases[name].checks.extend(runs.checks)


_run_ids = itertools.count()


def _clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def _bar(done: int, total: int, width: int = 10) -> str:
    filled = width * done // total if total else width
    return f"[green]{'━' * filled}[/green]{'─' * (width - filled)}"


#: Show a node next to its case only after this long; fast nodes would flicker the row.
_NODE_SHOWN_AFTER_S = 3.0
_NODES_SHOWN = 2


class _Progress:
    """Live rows on stderr in the spinner view ``abt run`` and ``abt test`` use: one per compile, then one
    per side's runs (X of Y, a bar, failures so far), redrawn every second so a long step never looks stuck.
    Silent when stderr isn't a TTY."""

    def __init__(self, view: SpanProgressView | None) -> None:
        self.view = view
        self.done = self.failed = self.running = self.total = 0
        self._runs: str | None = None
        self._open: list[str] = []
        self._ticker: asyncio.Task[None] | None = None
        # (run, node) -> (case, monotonic start) per execution; a node can run more than once at a time.
        self._nodes: dict[tuple[int, str], list[tuple[str, float]]] = {}

    def _right(self, key: str) -> str:
        assert self.view is not None
        clock = _clock(self.view.elapsed(key))
        if key != self._runs:
            return clock
        failed = f" [red]{self.failed} failed[/red]" if self.failed else ""
        running = f" · {self.running} running{self._where()}" if self.running else ""
        return f"{self.done}/{self.total} {_bar(self.done, self.total)}{failed}{running} · {clock}"

    def _where(self) -> str:
        """``(case: node 40s, …)`` for nodes running long enough to matter, so fast nodes add no noise."""
        now = time.monotonic()
        slow = sorted(
            (started, case, node)
            for (_, node), executions in self._nodes.items()
            for case, started in executions
            if now - started >= _NODE_SHOWN_AFTER_S
        )
        if not slow:
            return ""
        shown = [
            f"{escape(case)}: {escape(node)} {_clock(now - started)}" for started, case, node in slow[:_NODES_SHOWN]
        ]
        more = f", +{len(slow) - _NODES_SHOWN} more" if len(slow) > _NODES_SHOWN else ""
        return f" ({', '.join(shown)}{more})"

    def node(self, run: int, case: str, node: str, running: bool) -> None:
        if self.view is None:
            return
        if running:
            self._nodes.setdefault((run, node), []).append((case, time.monotonic()))
        elif executions := self._nodes.get((run, node)):
            executions.pop(0)
            if not executions:
                del self._nodes[(run, node)]

    def forget(self, run: int) -> None:
        for key in [k for k in self._nodes if k[0] == run]:
            del self._nodes[key]

    async def _redraw_every_second(self) -> None:
        while self.view is not None:
            for key in self._open:
                self.view.update_right(key, self._right(key))
            await asyncio.sleep(1)

    @asynccontextmanager
    async def _row(self, label: str) -> AsyncIterator[None]:
        view = self.view
        if view is None:
            yield
            return
        self._open.append(label)
        view.begin(label, label, right="0s")
        if self._ticker is None:
            self._ticker = asyncio.get_running_loop().create_task(self._redraw_every_second())
        yield  # on an error the row stays open, and stop() marks it failed
        self._open.remove(label)
        view.end(label, right=self._right(label))

    def step(self, label: str) -> AbstractAsyncContextManager[None]:
        return self._row(label)

    def runs(self, label: str, total: int) -> AbstractAsyncContextManager[None]:
        self.done, self.failed, self.running, self.total, self._runs = 0, 0, 0, total, label
        return self._row(label)

    def started(self) -> None:
        self.running += 1

    def finished(self, failed: bool) -> None:
        self.running -= 1
        self.done += 1
        self.failed += failed
        if self.view is not None and self._runs in self._open:
            self.view.update_right(self._runs, self._right(self._runs))

    def stop(self) -> None:
        """Call before anything prints to stdout: while live, the view routes stdout to stderr."""
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        if self.view is not None:
            self.view.stop(close_open_as="stopped")
            self.view = None
            print(file=sys.stderr)  # a gap before the report


def _pick_baseline(opts: BenchOptions, state: GitState | None) -> Baseline | None:
    if opts.no_baseline:
        return None
    if state is None:
        _err("not a git repository — scoring this checkout only")
        return None
    baseline = resolve_baseline(state, opts.against)
    if opts.against is None and baseline.sha == state.head and not state.dirty:
        _err(f"nothing to compare ({state.label}, no changes) — scoring this checkout only")
        return None
    return baseline


def _sides_for(bench: Benchmark, candidate: Side, base_side: Side | None) -> list[Side]:
    _validate(bench, candidate.manifest)
    # A copy per benchmark: benchmarks run at the same time and may target different workflows.
    candidate = replace(candidate, node_kinds=workflow_node_kinds(candidate.manifest, bench.workflow))
    if base_side is None:
        return [candidate]
    missing = missing_references(bench, base_side.manifest)
    if missing:
        raise AbtError(
            f"can't compare with {base_side.label}: it has no {', '.join(missing)} "
            "(renamed or added in your changes?). Run with --no-baseline to score this checkout alone.",
            code="E_BENCH_SHAPE",
        )
    try:
        _validate(bench, base_side.manifest)  # e.g. a source only the baseline has would be fetched live
    except AbtError as exc:
        raise AbtError(f"can't run on {base_side.label}: {exc}", code="E_BENCH_SHAPE") from exc
    return [replace(base_side, node_kinds=workflow_node_kinds(base_side.manifest, bench.workflow)), candidate]


def _side_order(n_sides: int, repetition: int) -> range:
    return range(n_sides) if repetition % 2 == 0 else range(n_sides - 1, -1, -1)


def _phases(n_sides: int, runs: int) -> list[tuple[int, list[int]]]:
    """``(side, repetitions)`` in running order. Each repetition swaps which side goes first; where one side ends a
    repetition and starts the next, the two rounds run as one phase, which saves a wait for the slowest run."""
    phases: list[tuple[int, list[int]]] = []
    for repetition in range(runs):
        for i in _side_order(n_sides, repetition):
            if phases and phases[-1][0] == i:
                phases[-1][1].append(repetition)
            else:
                phases.append((i, [repetition]))
    return phases


def _phase_label(name: str, reps: list[int], runs: int, *, alternating: bool) -> str:
    """ "round", so the label never reads as a second X/Y next to the row's run counter."""
    if runs == 1 or not alternating:
        return f"run {name}"
    first, last = reps[0] + 1, reps[-1] + 1
    return f"run {name} · round {first}/{runs}" if first == last else f"run {name} · rounds {first}-{last}/{runs}"


async def _repetitions(
    side: Side,
    bench: Benchmark,
    reps: list[int],
    judge: Judge,
    progress: _Progress,
    sem: asyncio.Semaphore,
    *,
    project_root: Path | None = None,
) -> list[SideResult]:
    """*reps* of one benchmark on one side, together. With stub_tools, repetition 0 finishes first so a stub
    that matched no tool stops the benchmark before the rest run with it live; other benchmarks don't wait."""

    def run(repetitions: list[int]) -> list[Coroutine[Any, Any, SideResult]]:
        return [_run_side(side, bench, r, judge, progress, sem, project_root=project_root) for r in repetitions]

    if bench.stub_tools and reps[0] == 0 and len(reps) > 1:
        return [*await _all(run(reps[:1])), *await _all(run(reps[1:]))]
    return await _all(run(reps))


async def _run_all(
    plan: list[tuple[Benchmark, list[Side]]],
    runs: int,
    judge: Judge,
    progress: _Progress,
    sem: asyncio.Semaphore,
    *,
    project_root: Path | None = None,
) -> list[list[SideResult]]:
    """Each benchmark's side results. One side at a time, every benchmark of that side at once: a run
    points the process-wide project root (``ABT_PROJECT_ROOT``: tools/, contracts/, ...) at its own
    checkout, so runs from the two sides must never overlap. Each repetition of ``--runs`` swaps which
    side goes first, so provider drift over the whole benchmark doesn't land on one side only. Both
    sides are graded against the ``golden`` baselines of *project_root* (your checkout), so they share
    one yardstick."""
    n_sides = len(plan[0][1])
    totals: dict[tuple[int, int], SideResult] = {}
    per_round = sum(len(bench.cases) for bench, _ in plan)
    for i, reps in _phases(n_sides, runs):
        label = _phase_label(plan[0][1][i].name, reps, runs, alternating=n_sides > 1)
        async with progress.runs(label, per_round * len(reps)):
            per_bench = await _all(
                [
                    _repetitions(sides[i], bench, reps, judge, progress, sem, project_root=project_root)
                    for bench, sides in plan
                ]
            )
        for b, parts in enumerate(per_bench):
            for part in parts:
                if (b, i) in totals:
                    _merge(totals[b, i], part)
                else:
                    totals[b, i] = part
    return [[totals[b, i] for i in range(n_sides)] for b in range(len(plan))]


def _report(
    bench: Benchmark, results: list[SideResult], judge: Judge, opts: BenchOptions, root: Path, setup: dict[str, Any]
) -> tuple[BenchSummary, Path]:
    summary = BenchSummary(
        name=bench.name,
        workflow=bench.workflow,
        runs=opts.runs,
        judge=judge.model_id or "",
        candidate=results[-1],
        baseline=results[0] if len(results) == 2 else None,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    results_dir = _fresh_dir(root / "target" / "bench", f"{stamp}-{slug(bench.name)}")
    write_results(results_dir, results, summary, bench, setup)
    _print_report(render_text(summary, results_dir=str(results_dir.relative_to(root))), verdict_mark(summary))
    if opts.output_md:
        with Path(opts.output_md).open("a", encoding="utf-8") as fh:
            fh.write(render_markdown(summary) + "\n")
    return summary, results_dir


async def run_bench(opts: BenchOptions) -> int:
    """Run the selected benchmarks; return the process exit code."""
    token = current_benchmark_active.set(True)
    progress = _Progress(create_span_progress_view())
    try:
        return await _run_bench(opts, progress)
    finally:
        progress.stop()
        current_benchmark_active.reset(token)


def _activate_profile(root: Path, opts: BenchOptions) -> None:
    """Publish the profile's `env:` block (e.g. MCP tokens) before anything compiles, like the CLI does.

    A missing profiles.yaml is fine for compile, so only an explicit missing --profiles-dir and a
    malformed profile are errors here, as they are for every other command.
    """
    from abt.exceptions import ProfileError
    from abt.profiles.loader import ProfilesDirMissingError, find_profiles_path
    from abt.runtime_context import activate_project, safe_activate_project

    try:
        find_profiles_path(root, opts.profiles_dir)
    except ProfilesDirMissingError as exc:
        raise ProfileError(str(exc), code="E_PROFILES_DIR_MISSING") from exc
    except FileNotFoundError:
        # No file on disk: env-only profiles still apply, otherwise profiles stay optional.
        safe_activate_project(root, profiles_dir=opts.profiles_dir, target=opts.target)
        return
    activate_project(root, profiles_dir=opts.profiles_dir, target=opts.target)


def _regressed(summaries: list[BenchSummary]) -> list[bool]:
    """``--fail-on-regression`` per benchmark. A suite of benchmarks gets one false alarm in 20 at most, so each
    "worse" is judged on its Holm-adjusted p-value; a side where nothing finished fails whatever the p-value."""
    # Every benchmark counts toward the family, improved ones and ones without a baseline included (their p is 1):
    # leaving them out after seeing the results would let a lucky pick of benchmarks dodge the correction.
    adjusted = holm([s.worse_p() for s in summaries])
    verdicts = []
    for s, p in zip(summaries, adjusted, strict=True):
        worse = s.regressed() and not s.candidate.run_error()
        failed = bool(s.candidate.run_error()) or (worse and p < ALPHA)
        if worse and not failed:
            _err(
                f"{s.name}: quality looks worse, but with {len(summaries)} benchmarks in this run "
                "that could be chance, so the gate passes"
            )
        verdicts.append(failed)
    return verdicts


def _quality_drop_not_ruled_out(summary: BenchSummary, margin: float) -> bool:
    """``--fail-on-quality-drop``: true unless the data shows your side is within *margin* points of the baseline."""
    bound = summary.quality_drop_bound()
    if bound is None:
        return False  # _gate_exit_code already said the gates were skipped
    lead = f"{summary.name}: can't confirm quality dropped by less than {margin:g} points"
    if bound.n == 0:
        _err(f"{lead}: no case finished on both sides.")
        return True
    if bound.low * 100 > -margin:
        return False
    # The interval counts two pseudo-cases (see compare_noninferior), so the real case count is two fewer.
    cases = bound.n - 2
    reach = 0.0
    if bound.n > 2 and bound.high > bound.low and bound.low > -math.inf:
        reach = (bound.high - bound.low) / 2 * (1 + Z80 / t_critical(bound.n - 1)) * 100
    if reach >= 100:
        _err(f"{lead}: {cases} cases are too few to tell. Add cases.")
        return True
    allowed = f"these results allow a drop of up to {min(-bound.low, 1.0) * 100:.0f} points."
    advice = (
        f" A suite this size can only confirm drops smaller than about {reach:.0f} points; add cases." if reach else ""
    )
    _err(f"{lead}: {allowed}{advice}")
    return True


def _gate_exit_code(summaries: list[BenchSummary], opts: BenchOptions) -> int:
    failed = False
    gated = (opts.fail_on_regression, opts.fail_on_quality_drop is not None, opts.fail_on_token_increase is not None)
    for s in summaries:
        if any(gated) and s.baseline is None:
            _err(f"{s.name}: gates skipped, nothing to compare with.")
    if opts.fail_on_regression:
        failed |= any(_regressed(summaries))
    if opts.fail_on_quality_drop is not None:
        margin = opts.fail_on_quality_drop
        failed |= any([_quality_drop_not_ruled_out(s, margin) for s in summaries])
    if opts.fail_on_token_increase is not None:
        failed |= any(
            bool(s.candidate.run_error()) or s.token_increase_over(opts.fail_on_token_increase) for s in summaries
        )
    return int(failed)


def _skipped_line(bench: Benchmark) -> str:
    return f"{bench.name}: skipped (nothing it uses changed)"


def _drop_unchanged(
    plan: list[tuple[Benchmark, list[Side]]],
    opts: BenchOptions,
    *,
    root: Path,
    base_root: Path | None,
    state: GitState | None,
    baseline: Baseline | None,
) -> list[tuple[Benchmark, list[Side]]]:
    """``--changed-only``: keep the benchmarks whose workflow, or the benchmark file, differs from the baseline."""
    if base_root is None or state is None or baseline is None:
        _err("--changed-only: nothing to compare with, running every benchmark.")
        return plan
    changed = changed_paths(root, base_root, repo_levels=len(state.project_rel.parts))
    changed_files = changed_benchmark_names(state, baseline)
    kept, skipped = [], []
    for bench, sides in plan:
        candidate, base = sides[-1].manifest, sides[0].manifest
        (kept if uses_changed_files(bench, candidate, base, changed, changed_files) else skipped).append((bench, sides))
    for bench, _ in skipped:
        _err(_skipped_line(bench))
    if skipped and opts.output_md:
        with Path(opts.output_md).open("a", encoding="utf-8") as fh:
            fh.writelines(f"{_skipped_line(bench)}\n\n" for bench, _ in skipped)
    return kept


async def _run_bench(opts: BenchOptions, progress: _Progress) -> int:
    # Lexical, not .resolve(): a git-sync-managed root may be a symlink that rotates mid-run.
    root = opts.project_root.absolute()
    async with progress.step("compile your changes"):
        state = git_state(root)
        _activate_profile(root, opts)
        candidate = await _compile_side("your changes", state.label if state else "this checkout", root, opts)
    benchmarks = select_benchmarks(candidate.manifest.benchmarks, opts.select, opts.test_name)
    if not benchmarks or opts.export:
        progress.stop()
    if not benchmarks:
        _err(f"no benchmarks found under {root / 'benchmarks'}")
        return 0
    if opts.export:
        from abt.bench.export import write_dataset

        count = write_dataset(benchmarks, Path(opts.export))
        print(f"Wrote {count} case(s) to {opts.export}", flush=True)
        return 0
    if opts.output_md:
        try:
            Path(opts.output_md).write_text("", encoding="utf-8")  # one invocation = one summary file
        except OSError as exc:
            raise AbtError(f"cannot write --output-md {opts.output_md}: {exc.strerror}", code="E_CLI_USAGE") from exc
    baseline = _pick_baseline(opts, state)
    judge = Judge.from_config(candidate.manifest.project_config)

    exit_code = 0
    with ExitStack() as stack:
        base_side: Side | None = None
        if baseline is not None and state is not None:
            async with progress.step(f"compile {baseline.label.removesuffix(' (merge-base)')}"):
                base_root = stack.enter_context(baseline_worktree(state, baseline, root))
                base_side = await _compile_side(baseline.ref, baseline.label, base_root, opts)
        # Validate every benchmark before running any, so a bad file doesn't waste the others' runs.
        plan = [(bench, _sides_for(bench, candidate, base_side)) for bench in benchmarks]
        if opts.changed_only:
            plan = _drop_unchanged(
                plan, opts, root=root, base_root=base_root if base_side else None, state=state, baseline=baseline
            )
            if not plan:
                progress.stop()
                return 0
        sem = asyncio.Semaphore(resolve_env_budget(_CONCURRENCY_ENV))
        # Workflows print their own output; the reports are the only thing that belongs on stdout.
        with open(os.devnull, "w") as devnull, redirect_stdout(devnull):
            results = await _run_all(plan, opts.runs, judge, progress, sem, project_root=root)
        progress.stop()
        threads = resolve_env_budget(_CONCURRENCY_ENV)
        done = [
            _report(
                bench,
                result,
                judge,
                opts,
                root,
                run_metadata(
                    bench,
                    sides,
                    runs=opts.runs,
                    threads=threads,
                    judge_model=judge.model_id,
                    state=state,
                    baseline=baseline,
                ),
            )
            for (bench, sides), result in zip(plan, results, strict=True)
        ]
        exit_code = _gate_exit_code([summary for summary, _ in done], opts)
        _point_latest(done[-1][1])
    return exit_code


__all__ = ["BenchOptions", "run_bench"]
