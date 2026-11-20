"""Grade an ``abt test`` run with the shared checks (``says``, ``contains``, ``called``, …).

Same engine as ``abt bench``: :func:`abt.evaluation.checks.grade`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from abt.evaluation.models import Checks
from abt.testing.models import AssertionResult

if TYPE_CHECKING:
    from abt.contracts.types import RunResult
    from abt.project import ProjectConfig


async def evaluate_checks(
    run_result: RunResult,
    checks: Checks,
    *,
    prompt: str,
    project_config: ProjectConfig | None,
    project_root: Path | None,
    context: str | None = None,
) -> list[AssertionResult]:
    """One :class:`AssertionResult` per check; ``says`` statements share one judge call.

    *context* (the thread so far) goes to the judge too, so a statement can refer to earlier turns.
    The run *is* the agent under test, so ``max_tokens`` counts the upstream agents it ran as well.
    """
    if checks == Checks():
        return []
    from abt.evaluation.checks import Output, grade, tools_called
    from abt.evaluation.judge import Judge

    judge = Judge.from_config(project_config)
    judged = bool(checks.says or checks.golden)
    judge_label = judge.model_label() if judged else ""
    out = Output(
        where="",
        text=run_result.text,
        structured=run_result.structured,
        tools=tools_called(run_result),
        tokens=run_result.total_input_tokens + run_result.total_output_tokens,
        seconds=run_result.elapsed_seconds,
    )
    case_input = f"Prompt:\n{prompt}"
    if context:
        case_input += f"\n\nThread so far:\n{context}"
    results = await grade([(out, checks)], case_input=case_input, judge=judge, project_root=project_root)
    return [
        AssertionResult(
            type=r.kind,
            label=r.label,
            passed=r.passed,
            reason=r.detail,
            judge_model_id=judge_label if r.kind in ("says", "golden") else "",
        )
        for r in results
    ]


__all__ = ["evaluate_checks"]
