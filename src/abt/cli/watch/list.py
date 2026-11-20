"""``abt watch list`` — list event triggers (what ``abt watch produce`` / ``abt watch run`` register)."""

from __future__ import annotations

import rich_click as click

from abt.cli._ui import error, plain
from abt.infra.terminal_style import styled, use_color
from abt.project import ProjectContext
from abt.project_root import require_project_root
from abt.triggers import discover_triggers
from abt.workflows import discover_workflows_dir


def _list_triggers(project_root: str) -> int:
    uc = use_color()
    root = require_project_root(project_root)
    ctx = ProjectContext.from_root(root)
    # Same choke point `watch produce`'s metadata-only path uses: no compile, no
    # context fetch — so this lists exactly what `abt watch produce` would register.
    try:
        triggers = discover_triggers(ctx.triggers_dir, project_name=root.name, project_root=root)
    except ValueError as exc:
        error(str(exc))
        return 1

    try:
        # Parse only: edge topology is validated by compile against every agent/source/prompt/exposure.
        workflows = discover_workflows_dir(ctx.workflows_dir, project_root=root, project_name=root.name)
    except Exception as exc:
        error(f"workflows/: {exc}")
        return 1

    triggered = {
        name: (workflow.trigger.ref, workflow.trigger.vars, triggers[workflow.trigger.ref])
        for name, workflow in workflows.items()
        if workflow.trigger is not None and workflow.trigger.ref in triggers
    }

    if not triggered:
        plain("No triggers declared (add a `trigger:` to a workflow under workflows/, backed by triggers/*.yaml).")
        return 0

    # Same trigger name bound to more than one workflow is exactly the footgun this list
    # surfaces: `abt watch` starts one event source per workflow, so a shared trigger resource
    # fires every bound workflow on the same event.
    by_trigger_name: dict[str, list[str]] = {}
    for name, (ref_name, _vars, _tr) in triggered.items():
        by_trigger_name.setdefault(ref_name, []).append(name)

    plain(f"{len(triggered)} trigger(s) — what `abt watch produce` / `abt watch run` register:")
    for name in sorted(triggered):
        ref_name, node_vars, tr = triggered[name]
        status = "enabled" if tr.enabled else "disabled"
        suffix = f"  [{tr.type}] ({status}) → workflow {name}  ({tr.source_path})"
        if uc:
            plain(styled(tr.name, fg="cyan", bold=True, use_c=True) + styled(suffix, dim=True, use_c=True))
        else:
            plain(f"{tr.name}{suffix}")
        for label, val in (("config", tr.config), ("filter", tr.filter), ("vars", node_vars)):
            if val:
                plain(f"    {label}: {val}")
        siblings = [n for n in by_trigger_name[ref_name] if n != name]
        if siblings:
            plain(f"    ⚠ shares trigger '{ref_name}' with: {', '.join(sorted(siblings))} — every event fires both")
    return 0


@click.command(
    "list",
    help="List event triggers and the workflows they arm (type, config) — what `abt watch produce` registers.",
)
@click.option(
    "--project-root", default=".", show_default=True, help="Project root containing workflows/ and triggers/."
)
def list_command(project_root: str) -> None:
    raise SystemExit(_list_triggers(project_root))
