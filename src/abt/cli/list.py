"""List agents and tags."""

from __future__ import annotations

import json
from pathlib import Path

import rich_click as click

from abt.cli._abt_errors import echo_abt_error
from abt.cli._flags import build_cli_flag_overrides, cli_invocation_scope, flags_click_options_for, prepare_cli_logging
from abt.cli._logging import _cli_file_log_capture, _resolve_workspace_base
from abt.cli._options import (
    PROFILES_DIR_OPTION_HELP,
    PROJECT_ROOT_OPTION_HELP,
    TARGET_OPTION_HELP,
    final_response_options,
    parse_cli_template_vars,
    quiet_option,
    template_vars_option,
)
from abt.cli._reporter import setup_cli_reporter
from abt.cli._ui import error, plain
from abt.commands.list import AgentWiringView, list_agent_display_rows, list_inventory, list_project
from abt.exceptions import AbtError
from abt.infra.terminal_style import styled, use_color
from abt.packages.discovery import installed_package_roots, list_package_templates
from abt.packages.spec import load_package_manifest


def _echo_agent_wiring(inv: AgentWiringView, *, uc: bool) -> None:
    def row(label: str, value: str) -> None:
        if uc:
            lab = styled(f"{label}", dim=True, use_c=True)
            val = styled(value, fg="cyan", use_c=True)
            plain(f"  {lab}  {val}")
        else:
            plain(f"  {label}  {value}")

    row("agent", inv.agent)
    row("retrievers", ", ".join(inv.retrievers) if inv.retrievers else "—")
    if inv.downstream_consumers:
        row("downstream consumers", ", ".join(inv.downstream_consumers))


def _echo_handler_inventory(project_root: str, *, uc: bool) -> int:
    """Print every discovered handler class with its ``__init__`` signature."""
    from abt.artifacts import compile_manifest

    manifest = compile_manifest(Path(project_root).resolve())
    if not manifest.handlers:
        plain("No handlers discovered under paths.handlers (see `abt init --with-handlers` for a starter).")
        return 0
    plain(f"Discovered {len(manifest.handlers)} handler class(es) under paths.handlers:")
    for name in sorted(manifest.handlers):
        h = manifest.handlers[name]
        header = f"{name}"
        suffix = f"  ({h.file_path}, async_run={h.is_async_run})"
        if uc:
            plain(styled(header, fg="cyan", bold=True, use_c=True) + styled(suffix, dim=True, use_c=True))
        else:
            plain(f"{header}{suffix}")
        if h.init_signature:
            for p in h.init_signature:
                default = f"={p.default_repr}" if p.default_repr else ""
                req = "" if p.required else " (optional)"
                plain(f"    - {p.name}: {p.annotation or 'Any'}{default}{req}")
        else:
            plain("    (no __init__ parameters)")
    return 0


def _list_command(
    project_root: str,
    *,
    target: str | None,
    profiles_dir: str | None,
    by_tags: bool,
    cli_template_vars: dict | None = None,
    list_selector: str | None = None,
    filter_agent: str | None = None,
    list_packages: bool = False,
    list_handlers: bool = False,
    as_json: bool = False,
) -> int:
    uc_out = use_color()
    pd = Path(profiles_dir).resolve() if profiles_dir else None
    try:
        if list_handlers:
            return _echo_handler_inventory(project_root, uc=uc_out)
        if list_packages:
            root = Path(project_root).resolve()
            inv = installed_package_roots(root)
            if not inv:
                plain("No packages under .abt_packages/ (run abt deps).")
                return 0
            plain("Installed packages:")
            for pr in inv:
                man = load_package_manifest(pr)
                nm = str(man.get("name") or pr.name)
                plain(f"  {nm}  ({pr.name})")
            rows = list_package_templates(root)
            plain("Agent templates (abt init --from-package <ref>):")
            if not rows:
                plain("  —")
            else:
                for pid, stem, _ in rows:
                    plain(f"  {pid}.{stem}")
            return 0
        if as_json:
            inventory = list_inventory(
                project_root,
                target=target,
                profiles_dir=pd,
                cli_vars=cli_template_vars,
                list_selector=list_selector,
            )
            plain(json.dumps(inventory, indent=2))
            return 0
        if filter_agent and filter_agent.strip():
            out = list_project(
                project_root,
                target=target,
                profiles_dir=pd,
                cli_vars=cli_template_vars,
                by_tags=by_tags,
                list_selector=list_selector,
                filter_agent=filter_agent,
            )
            if not isinstance(out, AgentWiringView):
                raise TypeError(f"Expected AgentWiringView from list_project(--agent), got {type(out).__name__}")
            _echo_agent_wiring(out, uc=uc_out)
        elif by_tags:
            out = list_project(
                project_root,
                target=target,
                profiles_dir=pd,
                cli_vars=cli_template_vars,
                by_tags=True,
                list_selector=list_selector,
            )
            if not isinstance(out, dict):
                raise TypeError(f"Expected dict from list_project(by_tags=True), got {type(out).__name__}")
            for tag in sorted(out):
                agents = ", ".join(sorted(out[tag]))
                if uc_out:
                    th = styled(f"{tag}:", bold=True, use_c=True)
                    plain(f"{th} {agents}")
                else:
                    plain(f"{tag}: {agents}")
        else:
            rows = list_agent_display_rows(
                project_root,
                target=target,
                profiles_dir=pd,
                cli_vars=cli_template_vars,
                list_selector=list_selector,
            )
            for name, tags in rows:
                if uc_out:
                    nm = styled(name, fg="cyan", bold=True, use_c=True)
                    line = nm
                    if tags:
                        line += styled(f"  [{', '.join(tags)}]", dim=True, use_c=True)
                    plain(line)
                else:
                    tag_str = f"  [{', '.join(tags)}]" if tags else ""
                    plain(f"{name}{tag_str}")
    except AbtError as exc:
        # Before the ValueError branch: UnknownAgentError is a ValueError, and must keep its own exit code.
        echo_abt_error(exc)
        return exc.exit_code
    except (ValueError, RuntimeError) as exc:
        error(str(exc))
        return 1

    return 0


@click.command(
    "list",
    help=(
        "List agents and their tags, or with --agent print one agent's own wiring: its retrievers "
        "and the agents that list it under subagents: (downstream consumers). Optional -s narrows agents: name, or "
        "tag:<tag>. With --agent, -s must include that agent. Cannot combine --agent with --tags."
    ),
)
@click.option(
    "--packages",
    "list_packages",
    is_flag=True,
    default=False,
    help="List installed abt packages and agent templates from .abt_packages/.",
)
@click.option(
    "--handlers",
    "list_handlers",
    is_flag=True,
    default=False,
    help="List discovered lifecycle handler classes under paths.handlers with their __init__ signature.",
)
@click.option(
    "-s",
    "--select",
    "list_selector",
    default=None,
    help="Optional filter: agent name, or tag:<tag> (tag: is list-only).",
)
@click.option(
    "--agent",
    "filter_agent",
    default=None,
    help=("Agent name: print its retrievers and downstream consumers as compiled."),
)
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option("--target", default=None, help=TARGET_OPTION_HELP)
@click.option("--profiles-dir", default=None, help=PROFILES_DIR_OPTION_HELP)
@click.option(
    "--tags",
    "by_tags",
    is_flag=True,
    default=False,
    help="Group output by tag (agents may appear under multiple tags)",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print agents and workflows as JSON (-s narrows agents only). Not combinable with --tags/--agent/--packages/--handlers.",
)
@quiet_option()
@template_vars_option
@flags_click_options_for("list")
@final_response_options
def _list_cmd(
    list_selector: str | None,
    filter_agent: str | None,
    list_packages: bool,
    list_handlers: bool,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    by_tags: bool,
    as_json: bool,
    quiet: bool,
    vars_raw: str | None,
    debug: bool | None,
    final_response: bool,
) -> None:
    cli_overrides = build_cli_flag_overrides(command="list", debug=debug)
    prepare_cli_logging(
        project_root=project_root,
        command="list",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc
    if as_json and (by_tags or filter_agent or list_packages or list_handlers):
        raise AbtError("--json cannot be combined with --tags, --agent, --packages or --handlers.", code="E_CLI_USAGE")
    setup_cli_reporter(
        project_root=project_root,
        command="list",
        cli_overrides=cli_overrides,
        final_response=final_response,
        quiet=quiet,
        no_progress=False,
    )
    with cli_invocation_scope(project_root=project_root, command="list", cli_overrides=cli_overrides):
        with _cli_file_log_capture(_resolve_workspace_base(project_root, None)):
            code = _list_command(
                project_root,
                target=target,
                profiles_dir=profiles_dir,
                by_tags=by_tags,
                cli_template_vars=cli_vars,
                list_selector=list_selector,
                filter_agent=filter_agent,
                list_packages=list_packages,
                list_handlers=list_handlers,
                as_json=as_json,
            )
    raise SystemExit(code)
