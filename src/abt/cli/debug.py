"""``abt debug`` — preflight: can I actually run right now?

Validates environment, project config, profile and the **live LLM connection**
without compiling the manifest. Rendering lives here (presentation); the verdict
and checks live in :mod:`abt.commands.debug` (pure, SDK-usable). All output goes
through :mod:`abt.cli._ui`, the single redaction chokepoint, so credentials that
leak into a connection error are masked.
"""

from __future__ import annotations

import rich_click as click

from abt.cli._options import common_project_options
from abt.cli._ui import plain
from abt.commands.debug import CheckState, DebugReport, run_debug
from abt.infra.terminal_style import styled, use_color

_SYMBOLS = {
    CheckState.OK: ("✓", "green"),
    CheckState.ERROR: ("✗", "red"),
    CheckState.SKIP: ("-", "cyan"),
    CheckState.INFO: (" ", None),
}


def _render(report: DebugReport) -> None:
    import sys

    uc = use_color(sys.stdout)
    for s in report.statuses:
        symbol, color = _SYMBOLS[s.state]
        mark = styled(symbol, fg=color, bold=True, use_c=uc) if color else symbol
        detail = f"  {s.detail}" if s.detail else ""
        plain(f"  {mark} {s.label}{detail}")

    plain("")
    failures = report.failures
    if not failures:
        plain(styled("All checks passed.", fg="green", bold=True, use_c=uc))
        return
    label = "check" if len(failures) == 1 else "checks"
    plain(styled(f"{len(failures)} {label} failed:", fg="red", bold=True, use_c=uc))
    for s in failures:
        plain(f"  {styled('✗', fg='red', use_c=uc)} {s.label}: {s.remediation}")


@click.command("debug", help="Preflight checks: config, profile, and live LLM connection (like `dbt debug`).")
@click.option(
    "--connection",
    "connection_only",
    is_flag=True,
    default=False,
    help="Only test the profile + live LLM connection; skip environment/project checks.",
)
@common_project_options
def _debug_cmd(
    connection_only: bool,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
) -> None:
    del workspace  # debug never runs an agent; no run workspace needed
    report = run_debug(
        project_root,
        profiles_dir=profiles_dir,
        target=target,
        connection_only=connection_only,
    )
    _render(report)
    raise SystemExit(0 if report.ok else 1)
