"""Singular test runner for cross-agent comparisons."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from abt.output.sink import NullRunOutputSink
from abt.testing.checks import evaluate_checks
from abt.testing.models import TestCaseResult
from abt.testing.singular.models import ComparisonArm, ComparisonFile, ComparisonTest

if TYPE_CHECKING:
    from abt import AgentBuildTool
    from abt.project import ProjectConfig


def _comparison_arm_row_caption(arm: ComparisonArm) -> str:
    label = arm.display_label()
    if arm.label is not None and str(arm.label).strip() and label.strip() != arm.agent.strip():
        return f"Arm · {label} (agent {arm.agent})"
    return f"Arm · {label}"


class ComparisonTestRunner:
    """Run one prompt across multiple agent arms and check each arm."""

    top_level_key = "comparison"

    def parse(self, raw: dict, path: Path) -> BaseModel:
        try:
            return ComparisonFile.model_validate(raw).comparison
        except Exception as exc:
            raise ValueError(f"Invalid comparison test file in {path}: {exc}") from exc

    async def run(
        self,
        spec: BaseModel,
        *,
        factory: AgentBuildTool,
        run_results_dir: Path | None = None,
        project_config: ProjectConfig | None = None,
        fail_fast: bool = False,
        project_root: Path | None = None,
    ) -> list[TestCaseResult]:
        comparison = spec if isinstance(spec, ComparisonTest) else ComparisonTest.model_validate(spec)
        rows: list[TestCaseResult] = []
        sink = NullRunOutputSink()

        async def _run_arm(arm) -> TestCaseResult:
            rb_kwargs: dict = {
                "run_results_dir": run_results_dir,
                "output_sink": sink,
                "skip_handlers": True,
            }
            if arm.model_id is not None and str(arm.model_id).strip():
                rb_kwargs["model_id"] = str(arm.model_id).strip()
            if arm.temperature is not None:
                rb_kwargs["temperature"] = arm.temperature
            run_result = await factory.run_by_name(arm.agent, comparison.prompt, **rb_kwargs)
            label = arm.display_label()
            row_name = f"{comparison.name}::{label}"
            if not run_result.ok:
                return TestCaseResult(
                    agent=arm.agent,
                    test_name=row_name,
                    passed=False,
                    assertions=[],
                    run_error=run_result.error or "Agent run failed",
                    display_kind="comparison_arm",
                    scenario_title=comparison.name,
                    row_caption=_comparison_arm_row_caption(arm),
                )
            assertions = await evaluate_checks(
                run_result,
                comparison.checks,
                prompt=comparison.prompt,
                project_config=project_config,
                project_root=project_root,
            )
            return TestCaseResult(
                agent=arm.agent,
                test_name=row_name,
                passed=all(a.passed for a in assertions),
                assertions=assertions,
                display_kind="comparison_arm",
                scenario_title=comparison.name,
                row_caption=_comparison_arm_row_caption(arm),
            )

        if fail_fast:
            for arm in comparison.agents:
                row = await _run_arm(arm)
                rows.append(row)
                if not row.passed:
                    break
        else:
            rows = list(await asyncio.gather(*[_run_arm(arm) for arm in comparison.agents]))

        return rows


__all__ = ["ComparisonTestRunner"]
