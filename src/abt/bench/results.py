"""What ``abt bench`` leaves under ``target/bench/<run>/``: a row per run, the setup of the run, every node's output."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import orjson

from abt.bench.baseline import Baseline, GitState
from abt.bench.execute import RunRecord, Side
from abt.bench.loader import slug
from abt.bench.models import Benchmark, Case
from abt.bench.report import BenchSummary, SideResult, render_markdown
from abt.bench.stats import ALPHA
from abt.evaluation.checks import CheckResult
from abt.profiles._context import active_profile_or_none
from abt.runtime.agent_build.agent_config import _resolve_model_kwargs


def _scores(checks: list[CheckResult], passed: bool, infra_error: bool) -> dict[str, float | None]:
    """One 0/1 score per check, plus ``case_pass``; ``None`` when a provider error left the run ungraded."""
    scores: dict[str, float | None] = {}
    for check in checks:
        key, n = check.label, 2
        while key in scores:
            key, n = f"{check.label} #{n}", n + 1
        scores[key] = 1.0 if check.passed else 0.0
    scores["case_pass"] = None if infra_error else float(passed)
    return scores


def _dumps(value: Any, *, indent: bool = False) -> bytes:
    """Strict JSON: a NaN/Infinity in a case's ``vars`` becomes ``null`` instead of breaking every strict reader."""
    option = orjson.OPT_NON_STR_KEYS | (orjson.OPT_INDENT_2 if indent else 0)
    return orjson.dumps(value, default=str, option=option)


def _abt_version() -> str:
    try:
        return version("abt-core")
    except PackageNotFoundError:  # source checkout without an installed distribution
        return "0.0.0"


def result_row(
    side_key: str,
    ref: str,
    case: Case | None,
    name: str,
    run: int,
    record: RunRecord,
    checks: list[CheckResult],
    *,
    benchmark: str,
) -> dict[str, Any]:
    """One run in the shape eval tools import (Braintrust's ``input`` / ``output`` / ``scores`` / ``metrics`` / ``metadata``)."""
    passed = all(c.passed for c in checks) and not record.infra_error
    final = record.nodes.get(record.path[-1]) if record.path else None
    return {
        "id": f"{name}/{side_key}/run{run}",
        "input": {"prompt": case.prompt, "sources": case.sources, "vars": case.vars} if case else {},
        "output": final.text if final else None,
        "scores": _scores(checks, passed, record.infra_error),
        "metrics": {
            "prompt_tokens": record.input_tokens,
            "completion_tokens": record.output_tokens,
            "tokens": record.tokens,
            "start": round(record.started_at, 3),
            "end": round(record.started_at + record.elapsed, 3),
            "duration_s": round(record.elapsed, 3),
        },
        "error": record.error or None,
        "metadata": {
            "case": name,
            # The ``id`` of this case's row in the ``--export`` dataset, to join results to cases.
            "dataset_id": f"{benchmark}/{name}",
            "side": side_key,
            "ref": ref,
            "run": run,
            "passed": passed,
            "ok": record.ok,
            "infra_error": record.infra_error,
            "path": list(record.path),
            "tools": {node: sorted(out.tools) for node, out in record.nodes.items() if out.tools},
            "checks": [asdict(c) for c in checks],
        },
    }


def _side_setup(
    key: str, side: Side, state: GitState | None, baseline: Baseline | None, profile: Any
) -> dict[str, Any]:
    agents: dict[str, Any] = {}
    for node, kind in side.node_kinds.items():
        agent = side.manifest.agents.get(node) if kind == "agent" else None
        if agent is not None:
            # The settings the model is built with: project and agent layers, then the profile's (llm_providers).
            effective = _resolve_model_kwargs(agent, side.manifest.project_config.for_agent(node))
            if profile is not None:
                effective = profile.to_model_kwargs(effective)
            agents[node] = {
                "model_id": agent.model_id or ((profile.model_id or None) if profile else None),
                "temperature": effective.get("temperature"),
                "reasoning_effort": effective.get("reasoning_effort"),
            }
    setup: dict[str, Any] = {"ref": side.label, "agents": agents}
    if key == "baseline" and baseline is not None:
        setup["sha"] = baseline.sha
    elif key == "candidate" and state is not None:
        setup.update(sha=state.head, dirty=state.dirty)
    return setup


def run_metadata(
    bench: Benchmark,
    sides: list[Side],
    *,
    runs: int,
    threads: int,
    judge_model: str | None,
    state: GitState | None,
    baseline: Baseline | None,
) -> dict[str, Any]:
    """What it takes to reproduce a run: versions, shas, models per agent, judge, settings, the tests applied.

    Model *ids*, temperatures and reasoning effort only: other model kwargs may carry credentials.
    """
    keys = ("baseline", "candidate") if len(sides) == 2 else ("candidate",)
    # An agent without its own model runs on the profile's, so that is the id worth recording.
    profile = active_profile_or_none()
    cases = json.dumps([c.model_dump(mode="json") for c in bench.cases], sort_keys=True).encode()
    return {
        "abt_version": _abt_version(),
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "benchmark": {"name": bench.name, "workflow": bench.workflow, "sha256": hashlib.sha256(cases).hexdigest()},
        "runs": runs,
        "threads": threads,
        "judge_model": judge_model or ((profile.model_id or None) if profile else None),
        "side_order": "single side" if len(sides) == 1 else "alternating" if runs > 1 else "baseline first",
        "stub_tools": sorted(bench.stub_tools),
        "statistics": {
            "alpha": ALPHA,
            "quality": "sign-flip mid-p on per-case pass-rate differences",
            "tokens": "paired t on log(candidate / baseline) per case",
            "quality_drop_gate": "lower end of a 95% paired-t interval on the pass-rate change, with two +/-1 pseudo-cases",
            "regression_gate": "Holm correction across benchmarks",
        },
        "sides": {key: _side_setup(key, side, state, baseline, profile) for key, side in zip(keys, sides, strict=True)},
    }


def write_results(
    results_dir: Path,
    sides: list[SideResult],
    summary: BenchSummary,
    bench: Benchmark,
    setup: dict[str, Any],
) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    cases = {c.name: c for c in bench.cases}
    with (results_dir / "results.jsonl").open("wb") as fh:
        for side_key, side in zip(("baseline", "candidate") if len(sides) == 2 else ("candidate",), sides, strict=True):
            for test_name, runs in side.cases.items():
                for i, (record, checks) in enumerate(zip(runs.records, runs.checks, strict=True), start=1):
                    row = result_row(
                        side_key, side.ref, cases.get(test_name), test_name, i, record, checks, benchmark=bench.name
                    )
                    fh.write(_dumps(row) + b"\n")
                    run_dir = results_dir / "outputs" / slug(test_name) / side_key / f"run{i}"
                    for node, out in record.nodes.items():
                        if out.text:
                            run_dir.mkdir(parents=True, exist_ok=True)
                            (run_dir / f"{slug(node)}.md").write_text(out.text, encoding="utf-8")
    (results_dir / "run.json").write_bytes(_dumps(setup, indent=True) + b"\n")
    (results_dir / "summary.md").write_text(render_markdown(summary), encoding="utf-8")


__all__ = ["result_row", "run_metadata", "write_results"]
