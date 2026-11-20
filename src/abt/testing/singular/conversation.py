"""Singular test runner for multi-turn conversations."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from abt.output.sink import NullRunOutputSink
from abt.testing.checks import evaluate_checks
from abt.testing.models import TestCaseResult
from abt.testing.singular.models import ConversationFile, ConversationTest

if TYPE_CHECKING:
    from abt import AgentBuildTool
    from abt.project import ProjectConfig


class ConversationTestRunner:
    """Execute turn-by-turn prompts for one agent."""

    top_level_key = "conversation"

    def parse(self, raw: dict, path: Path) -> BaseModel:
        try:
            return ConversationFile.model_validate(raw).conversation
        except Exception as exc:
            raise ValueError(f"Invalid conversation test file in {path}: {exc}") from exc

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
        conv = spec if isinstance(spec, ConversationTest) else ConversationTest.model_validate(spec)
        sink = NullRunOutputSink()
        rows: list[TestCaseResult] = []
        # Accumulate conversation history across turns so each turn sees prior exchanges.
        history: list[str] = []
        if conv.context:
            history.append(conv.context)
        for idx, turn in enumerate(conv.turns, start=1):
            thread_context = "\n\n".join(history) if history else None
            run_result = await factory.run_by_name(
                conv.agent,
                turn.prompt,
                thread_context=thread_context,
                output_sink=sink,
                run_results_dir=run_results_dir,
                skip_handlers=True,
            )
            row_name = f"{conv.name}::turn_{idx}"
            if not run_result.ok:
                rows.append(
                    TestCaseResult(
                        agent=conv.agent,
                        test_name=row_name,
                        passed=False,
                        assertions=[],
                        run_error=run_result.error or "Agent run failed",
                        display_kind="conversation_turn",
                        scenario_title=conv.name,
                        row_caption=f"Turn {idx}",
                    )
                )
                # Still record the failed prompt in history (no response text).
                history.append(f"User: {turn.prompt}\nAssistant: [run failed]")
                if fail_fast:
                    return rows
                continue
            assertions = await evaluate_checks(
                run_result,
                turn.checks,
                prompt=turn.prompt,
                project_config=project_config,
                project_root=project_root,
                context=thread_context,
            )
            row = TestCaseResult(
                agent=conv.agent,
                test_name=row_name,
                passed=all(a.passed for a in assertions),
                assertions=assertions,
                display_kind="conversation_turn",
                scenario_title=conv.name,
                row_caption=f"Turn {idx}",
            )
            rows.append(row)
            # Append this turn's exchange to history so subsequent turns have context.
            history.append(f"User: {turn.prompt}\nAssistant: {run_result.text}")
            if fail_fast and not row.passed:
                return rows
        return rows


__all__ = ["ConversationTestRunner"]
