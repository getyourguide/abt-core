"""Bridge Click commands to :class:`~abt.runner.AbtRunner`: parse → invoke → render.

The three execution commands (``run``, ``dispatch``, ``test``) are
presentation shims: Click parses flags, this module invokes the runner (the
single orchestration path shared with the SDK and ``abt watch``), and the
command body renders the outcome. Anything that changes *what executes*
belongs in ``abt.runner`` / ``abt.commands`` — never in ``abt.cli``.
"""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any

import rich_click as click

from abt.exceptions import AbtError

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.runner.core import AbtRunnerResult

__all__ = ["invoke_runner_for_cli", "render_dry_run_result", "route_auto_query_for_cli"]


def invoke_runner_for_cli(
    command: str,
    *,
    project_root: str,
    manifest: WritableManifest | None = None,
    **invoke_kwargs: Any,
) -> AbtRunnerResult:
    """Run one abt command through :class:`AbtRunner` and normalize failures.

    Raises :class:`AbtError` subclasses: typed
    errors pass through; boundary exceptions (``ValueError`` / ``RuntimeError``
    / ``FileNotFoundError`` / ``TypeError``) are normalized via
    :func:`~abt.exceptions.raise_boundary_error` with exit code 1.
    """
    from abt.checkpoint.thread_id import CheckpointConfigError
    from abt.exceptions import raise_boundary_error
    from abt.runner import AbtRunner

    # None means "flag not given" for every CLI option — drop instead of
    # forwarding (several kwargs coercions str() their value unconditionally).
    kwargs = {k: v for k, v in invoke_kwargs.items() if v is not None}
    runner = AbtRunner(project_root=project_root, manifest=manifest)
    res = asyncio.run(runner.ainvoke([command], publish_profile_env=True, **kwargs))
    exc = res.exception
    if exc is not None:
        if isinstance(exc, AbtError):
            raise exc
        if isinstance(exc, (FileNotFoundError, RuntimeError, ValueError, TypeError, CheckpointConfigError)):
            raise raise_boundary_error(exc, exit_code=1) from exc
        raise exc
    return res


def render_dry_run_result(res: AbtRunnerResult) -> None:
    """Render the typed plan carried by a ``--dry-run`` runner result and exit 0."""
    from abt.cli._render.dry_run_render import render_dry_run_plan_for_cli

    if res.plan is None:  # defensive: runner contract guarantees plan on dry-run
        raise AbtError("dry-run produced no plan", code="E_RUNTIME")
    render_dry_run_plan_for_cli(res.plan)
    raise SystemExit(0)


def route_auto_query_for_cli(
    auto_query: str,
    *,
    command: str,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    cli_vars: dict[str, object] | None,
    yes: bool,
    manifest: WritableManifest | None = None,
    **compile_kwargs: Any,
) -> tuple[str, WritableManifest]:
    """Shared ``--auto`` flow for ``abt run``.

    Compiles the full project through the runner (unless *manifest* is
    supplied, e.g. ``--manifest``), routes with
    :func:`~abt.commands.routing.route_for_project`, previews, and asks for
    interactive confirmation. Extra *compile_kwargs* (lazy/live_compile/…) are forwarded
    to the compile invocation so the routing manifest matches what the
    execution step would compile. Returns ``(agent_selector, manifest)`` — pass the manifest to the execution invocation so it is
    compiled exactly once.
    """
    from abt.cli._routing_preview import emit_routing_preview
    from abt.cli._ui import error
    from abt.commands.routing import (
        route_for_project,
        routing_decision_to_execution_plan,
    )

    if manifest is None:
        res = invoke_runner_for_cli(
            "compile",
            project_root=project_root,
            target=target,
            profiles_dir=profiles_dir,
            vars=cli_vars,
            **compile_kwargs,
        )
        manifest = res.result
    try:
        decision = asyncio.run(
            route_for_project(
                auto_query,
                manifest,
                project_root=project_root,
                target=target,
                profiles_dir=profiles_dir,
            )
        )
    except ValueError as exc:
        error(str(exc))
        raise SystemExit(1) from exc
    except AbtError:
        raise
    except Exception as exc:
        error(f"routing failed: {exc}")
        raise SystemExit(1) from exc
    emit_routing_preview(auto_query, decision)
    skip_confirm = yes or not sys.stdin.isatty()
    if not skip_confirm:
        if not click.confirm(f"Proceed with this {command}?", default=True):
            raise SystemExit(0)
    plan = routing_decision_to_execution_plan(decision)
    assert plan.selected is not None
    return plan.selected.name, manifest
