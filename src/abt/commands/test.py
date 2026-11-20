"""Run YAML test suites (shared CLI + SDK)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt import AgentBuildTool
from abt.infra.io.workspace import run_results_dir_from_workspace
from abt.output.progress import SpanProgressView, create_span_progress_view
from abt.profiles.models import ProfileTarget
from abt.testing.loader import load_singular_tests, load_test_suites
from abt.testing.models import TestCaseResult
from abt.testing.runner import run_all_suites, run_singular_tests

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


async def test_project(
    project_root: str | Path,
    *,
    manifest: WritableManifest,
    agent_names: list[str] | None = None,
    test_name: str | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    workspace: str | None = None,
    fail_fast: bool = False,
    publish_profile_env: bool = True,
    progress: SpanProgressView | None = None,
    quiet: bool = False,
    no_progress: bool = False,
    debug: bool = False,
    final_response: bool = False,
) -> list[TestCaseResult]:
    """Execute LLM-judge suites; optionally filter by agent name(s) and/or a single test name.

    When *progress* is ``None``, the function builds its own
    :class:`~abt.output.progress.SpanProgressView` from the CLI flags (same
    factory ``abt run`` uses) and tears it down on exit. Pass a view
    explicitly to share a single rendering surface across multiple
    ``test_project`` invocations (e.g. from an SDK driver).
    """
    pd = Path(profiles_dir).resolve() if profiles_dir else None
    factory = AgentBuildTool(
        project_root=project_root,
        manifest=manifest,
        target=target,
        profiles_dir=pd,
        profile=profile,
        publish_profile_env=publish_profile_env,
    )
    run_results_dir = run_results_dir_from_workspace(workspace)
    project_config = manifest.project_config

    suites = load_test_suites(
        factory.context.tests_dir,
        agents_dir=factory.context.agents_dir,
        agent_filter=(set(agent_names) if agent_names else None),
        test_name=test_name,
    )
    singular = load_singular_tests(
        factory.context.tests_dir,
        agent_filter=(set(agent_names) if agent_names else None),
        test_name=test_name,
    )
    if not suites and not singular:
        return []

    owned_progress = progress is None
    view = progress or create_span_progress_view(
        quiet=quiet,
        no_progress=no_progress,
        debug=debug,
        final_response=final_response,
    )

    completed_normally = False
    try:
        out = await run_all_suites(
            suites,
            factory,
            run_results_dir=run_results_dir,
            project_config=project_config,
            fail_fast=fail_fast,
            progress=view,
        )
        if fail_fast and any(not r.passed for r in out):
            completed_normally = True
            return out
        singular_rows = await run_singular_tests(
            singular,
            factory,
            run_results_dir=run_results_dir,
            project_config=project_config,
            fail_fast=fail_fast,
            progress=view,
        )
        completed_normally = True
        return out + singular_rows
    finally:
        if owned_progress and view is not None:
            # Only stamp dangling rows as "interrupted" on an abnormal exit
            # (exception / cancellation). On normal completion the progress
            # table is already fully closed and stop() is a clean teardown.
            view.stop(close_open_as=None if completed_normally else "interrupted")
