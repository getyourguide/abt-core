"""``abt graph`` — render a workflow's resolved topology (read-only, no LLM calls)."""

from __future__ import annotations

import rich_click as click

from abt.cli._options import PROJECT_ROOT_OPTION_HELP
from abt.cli._ui import plain
from abt.commands.graph_render import load_workflow, render_workflow
from abt.project_root import require_project_root


@click.command(
    "graph",
    help=(
        "Render a workflow's resolved topology from workflows/*.yaml as a tree: order, "
        "branches, fan-in nodes, loop-backs, `respond:` literal terminals, and the variables "
        "the trigger binds. Read-only — no LLM calls, no dispatch."
    ),
)
@click.argument("workflow_name")
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "mermaid"]),
    default="text",
    show_default=True,
    help="Output format.",
)
def _graph_cmd(workflow_name: str, project_root: str, fmt: str) -> None:
    root = require_project_root(project_root)
    workflow = load_workflow(root, workflow_name)
    output = render_workflow(workflow, fmt=fmt)
    plain(output)
    raise SystemExit(0)
