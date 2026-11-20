"""Grade one run against a case's ``agents:`` (one entry per agent)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from abt.evaluation.checks import CheckResult, Output, grade

if TYPE_CHECKING:
    from abt.bench.execute import RunRecord
    from abt.bench.models import Case
    from abt.evaluation.judge import Judge
    from abt.evaluation.models import Checks


def format_case_input(case: Case) -> str:
    parts: list[str] = []
    if case.prompt:
        parts.append(f"Prompt:\n{case.prompt}")
    for name, payload in case.sources.items():
        parts.append(f"Source `{name}`:\n{payload}")
    if case.vars:
        parts.append("Vars: " + ", ".join(f"{k}={v}" for k, v in case.vars.items()))
    return "\n\n".join(parts) or "(none)"


async def grade_run(
    record: RunRecord, case: Case, judge: Judge, *, project_root: Path | None = None
) -> list[CheckResult]:
    if not record.ok:
        return [CheckResult("run finished", False, record.error or "run failed")]
    missing: list[CheckResult] = []
    outputs: list[tuple[Output, Checks]] = []
    for node, checks in case.agents.items():
        ran = record.nodes.get(node)
        if ran is None:
            missing.append(CheckResult(f"{node} ran", False, "did not run", "ran"))
            continue
        out = Output(node, ran.text, ran.structured, ran.tools, tokens=ran.tokens, seconds=record.elapsed)
        outputs.append((out, checks))
    graded = await grade(outputs, case_input=format_case_input(case), judge=judge, project_root=project_root)
    return missing + graded


__all__ = ["format_case_input", "grade_run"]
