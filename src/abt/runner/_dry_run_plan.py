"""Dry-run :class:`DryRunPlan` builders for :class:`~abt.runner.AbtRunner`.

Split from ``runner/core.py`` to keep ``AbtRunner`` narrowly about argument
parsing + command dispatch; the plan-shape construction per command lives here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.commands.dry_run import (
    DryRunPlan,
    build_run_agent_section,
    build_test_section,
    dry_run_plan_to_dict,
    make_plan_header,
)
from abt.runner.cli_args import RunnerInvokeOptions
from abt.runner.preparation import _RunPrep, _TestPrep

__all__ = ["run_plan", "test_plan"]


def run_plan(prep: _RunPrep, opts: RunnerInvokeOptions) -> tuple[DryRunPlan, dict[str, Any]]:
    pr, pname, schema_v, ph = make_plan_header("run", manifest=prep.manifest, project_root=prep.root)
    assert prep.selected is not None
    assert prep.resolved_prompt is not None
    stem = (opts.prompt or "").strip() or "(empty)"
    sec = build_run_agent_section(
        prep.manifest,
        prep.selected,
        resolved_prompt=prep.resolved_prompt,
        prompt_stem_or_raw=stem,
        project_root=prep.root,
    )
    plan = DryRunPlan("run", pr, pname, schema_v, ph, sec)
    return plan, dry_run_plan_to_dict(plan)


def test_plan(prep: _TestPrep) -> tuple[DryRunPlan, dict[str, Any]]:
    root_path = Path(prep.project_root)
    pr, pname, schema_v, ph = make_plan_header("test", manifest=prep.runtime_manifest, project_root=root_path)
    sec = build_test_section(
        project_root=root_path,
        agent_names=prep.agent_names,
        test_name=prep.test_name,
    )
    plan = DryRunPlan("test", pr, pname, schema_v, ph, sec)
    return plan, dry_run_plan_to_dict(plan)
