"""``abt.singular_tests`` example: a one-agent, one-prompt smoke test.

A file under ``tests/*.yaml`` whose top-level key is ``smoke`` is parsed and
run by this class — the same mechanism the built-in ``comparison`` and
``conversation`` runners use, just with the smallest possible contract:
run the agent once, pass if it returned any non-empty text.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from abt.output.sink import NullRunOutputSink
from abt.testing.models import TestCaseResult

if TYPE_CHECKING:
    from abt import AgentBuildTool
    from abt.project import ProjectConfig


class SmokeSpec(BaseModel):
    agent: str
    prompt: str


class SmokeTestRunner:
    top_level_key = "smoke"

    def parse(self, raw: dict[str, Any], path: Path) -> BaseModel:
        try:
            return SmokeSpec.model_validate(raw["smoke"])
        except Exception as exc:
            raise ValueError(f"Invalid smoke test file in {path}: {exc}") from exc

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
        smoke = spec if isinstance(spec, SmokeSpec) else SmokeSpec.model_validate(spec)
        run_result = await factory.run_by_name(
            smoke.agent,
            smoke.prompt,
            run_results_dir=run_results_dir,
            output_sink=NullRunOutputSink(),
            skip_handlers=True,
        )
        passed = run_result.ok and bool((run_result.text or "").strip())
        return [
            TestCaseResult(
                agent=smoke.agent,
                test_name=f"smoke::{smoke.agent}",
                passed=passed,
                assertions=[],
                run_error="" if passed else (run_result.error or "empty response"),
                display_kind="suite",
            )
        ]


smoke_test_runner = SmokeTestRunner()

__all__ = ["SmokeSpec", "SmokeTestRunner", "smoke_test_runner"]
