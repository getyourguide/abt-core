"""``abt lint [--fix]`` — normalize agent .md and standalone-resource .yaml formatting."""

from __future__ import annotations

import sys

import rich_click as click

from abt.cli._options import PROJECT_ROOT_OPTION_HELP
from abt.cli._ui import plain
from abt.commands.lint import lint_project
from abt.infra.terminal_style import echo_error, styled, use_color
from abt.project_root import require_project_root


@click.command(
    "lint",
    help=(
        "Check agent .md and standalone-resource .yaml files for formatting consistency.\n\n"
        "Compares each file against abt's canonical formatting. "
        "Exits 1 if any files need reformatting. Use --fix to rewrite them in-place."
    ),
)
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option(
    "--fix",
    is_flag=True,
    default=False,
    help="Rewrite files to canonical format in-place.",
)
def _lint_cmd(project_root: str, fix: bool) -> None:
    uc = use_color()
    root = require_project_root(project_root)
    try:
        dirty = lint_project(root, fix=fix)
    except Exception as exc:
        echo_error(str(exc), use_c=use_color(sys.stderr))
        raise SystemExit(1) from exc

    if not dirty:
        if uc:
            plain(styled("✓ ", fg="green", bold=True, use_c=True) + "All files are properly formatted.")
        else:
            plain("All files are properly formatted.")
        return

    verb = "Reformatted" if fix else "Would reformat"
    for rel in dirty:
        plain(f"  {rel}")
    count = len(dirty)
    suffix = f"{count} file{'s' if count != 1 else ''}"
    if fix:
        if uc:
            plain(styled("✓ ", fg="green", bold=True, use_c=True) + f"{verb} {suffix}.")
        else:
            plain(f"{verb} {suffix}.")
    else:
        if uc:
            plain(styled("✗ ", fg="red", bold=True, use_c=True) + f"{verb} {suffix}. Run `abt lint --fix` to fix.")
        else:
            plain(f"{verb} {suffix}. Run `abt lint --fix` to fix.")
        raise SystemExit(1)
