"""``abt clean`` — remove workspace artifacts (dbt-style)."""

from __future__ import annotations

import sys

import rich_click as click

from abt.cli._options import PROJECT_ROOT_OPTION_HELP, WORKSPACE_OPTION_HELP
from abt.cli._ui import plain
from abt.commands.clean import clean_project, clean_runs, preview_clean_project
from abt.infra.terminal_style import echo_error, styled, use_color


@click.command("clean", help="Remove workspace artifacts. Use --runs to prune old run_results only.")
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option("--workspace", default=None, help=WORKSPACE_OPTION_HELP)
@click.option("--runs", is_flag=True, default=False, help="Only prune run_results (keep compiled artifacts).")
@click.option("--keep", type=int, default=None, help="Keep the N most recent runs (used with --runs).")
@click.option("--older-than", type=float, default=None, help="Remove runs older than N days (used with --runs).")
@click.option("--dry-run", is_flag=True, default=False, help="Show what would be removed without deleting.")
def _clean_cmd(
    project_root: str, workspace: str | None, runs: bool, keep: int | None, older_than: float | None, dry_run: bool
) -> None:
    uc = use_color()
    try:
        if runs:
            if keep is None and older_than is None:
                echo_error(
                    "--runs requires at least one of: --keep N or --older-than DAYS", use_c=use_color(sys.stderr)
                )
                raise SystemExit(2)
            removed, kept = clean_runs(
                project_root, workspace=workspace, keep=keep, older_than_days=older_than, dry_run=dry_run
            )
            if dry_run:
                plain(f"(dry-run) Would remove {removed} run(s), keep {kept}")
            elif uc:
                plain(styled("✓ ", fg="green", bold=True, use_c=True) + f"Removed {removed} run(s), kept {kept}")
            else:
                plain(f"Removed {removed} run(s), kept {kept}")
        elif dry_run:
            art, doomed = preview_clean_project(project_root, workspace=workspace)
            plain(f"(dry-run) Would remove {len(doomed)} item(s) under: {art}")
            for path in doomed:
                plain(f"  {art.name if path == art else path.relative_to(art)}")
        else:
            art = clean_project(project_root, workspace=workspace)
            if uc:
                plain(styled("✓ ", fg="green", bold=True, use_c=True) + f"Cleaned artifacts under: {art}")
            else:
                plain(f"Cleaned artifacts under: {art}")
    except OSError as exc:
        echo_error(str(exc), use_c=use_color(sys.stderr))
        raise SystemExit(1) from exc
