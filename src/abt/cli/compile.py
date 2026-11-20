"""Compile command and helpers."""

from __future__ import annotations

from pathlib import Path

import rich_click as click

from abt.artifacts import WritableManifest
from abt.cli._flags import build_cli_flag_overrides, flags_click_options_for, prepare_cli_logging
from abt.cli._logging import _cli_file_log_capture, _resolve_workspace_base
from abt.cli._options import (
    PROFILES_DIR_OPTION_HELP,
    PROJECT_ROOT_OPTION_HELP,
    TARGET_OPTION_HELP,
    final_response_options,
    parse_cli_template_vars,
    quiet_progress_options,
    template_vars_option,
)
from abt.cli._reporter import cli_reporter_from_flags
from abt.cli._stateless import cli_stateless_scope
from abt.cli._ui import error, plain
from abt.commands.compile import compile_project
from abt.commands.flags import effective_debug, effective_live_compile
from abt.exceptions import AbtError
from abt.infra.terminal_style import styled, use_color
from abt.log import get_logger

logger = get_logger(__name__)


def _compile_command(
    project_root: str,
    *,
    target: str | None,
    profiles_dir: str | None,
    no_manifest: bool = False,
    cli_template_vars: dict | None = None,
    compile_selector: str | None = None,
    lazy: bool | None = None,
    live: bool = False,
    no_partial_parse: bool = False,
    debug: bool = False,
    final_response: bool = False,
    quiet: bool = False,
    no_progress: bool = False,
    stateless: bool = False,
    exec_workspace: str | None = None,
    show_request: str | None = None,
) -> int:
    """Parse agents, validate the DAG, and write target/manifest.json."""
    uc_out = use_color()
    # Side-effect: auto-subscribes the reporter to the active EventBus so
    # compile-phase events (banner/step/cache_*) render on stderr. Process
    # exit tears the subscription down; no explicit close needed.
    if not debug:
        cli_reporter_from_flags(
            debug=debug,
            final_response=final_response,
            quiet=quiet,
            no_progress=no_progress,
        )
    try:
        manifest = compile_project(
            project_root,
            target=target,
            profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
            cli_vars=cli_template_vars,
            compile_selector=compile_selector,
            write_manifest_file=not no_manifest,
            no_manifest=no_manifest,
            write_compiled=not no_manifest,
            lazy=lazy,
            live=live,
            use_partial_parse=not no_partial_parse,
            stateless=stateless,
            workspace=exec_workspace,
        )
    except AbtError as exc:
        error(str(exc))
        return exc.exit_code
    except (ValueError, RuntimeError) as exc:
        error(str(exc))
        return 1

    selective_ui = bool((compile_selector or "").strip())
    n = len(manifest.agents)
    selector_label = (compile_selector or "").strip()
    fully = sum(1 for ar in manifest.agents.values() if ar.compiled)
    head = (
        f"Compiled {fully} of {n} agent(s) for selective -s scope '{selector_label}'; "
        "manifest.json describes all of them."
        if selective_ui
        else f"Compiled {n} agent(s)."
    )
    if uc_out:
        plain(styled("✓ ", fg="green", bold=True, use_c=True) + styled(head, bold=True, use_c=True))
    else:
        plain(head)

    if not no_manifest and not stateless:
        from abt.cli.project_root import resolve_cli_project_root
        from abt.project import ProjectContext

        ctx = ProjectContext.from_root(resolve_cli_project_root(project_root))
        manifest_path = ctx.workspace / "target" / "manifest.json"
        mp = str(manifest_path)
        if uc_out:
            plain(styled(f"Manifest written to: {mp}", dim=True, use_c=True))
        else:
            plain(f"Manifest written to: {mp}")

        compiled_dir = ctx.workspace / "target" / "compiled" / manifest.metadata.project_name
        counts = {
            # Matches write_compiled_files(), which skips not-compiled agents —
            # len(manifest.agents) would overcount once a selector leaves agents unrendered.
            "agents": sum(1 for ar in manifest.agents.values() if ar.is_runnable),
            "prompts": len(manifest.prompts),
        }
        total = sum(counts.values())
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
        cd = str(compiled_dir)
        line = f"Compiled {total} file(s) to: {cd}  ({summary})"
        if uc_out:
            plain(styled(line, dim=True, use_c=True))
        else:
            plain(line)

    if show_request:
        return _print_model_request(manifest, show_request, project_root=project_root)
    return 0


def _print_model_request(manifest: WritableManifest, agent: str, *, project_root: str) -> int:
    import asyncio

    from abt.cli.project_root import resolve_cli_project_root
    from abt.commands.show_request import build_model_request, render_model_request

    if agent not in manifest.agents:
        known = ", ".join(sorted(manifest.agents)) or "(none)"
        error(f"Unknown agent {agent!r} for --show-request. Known: {known}")
        return 1
    try:
        preview = asyncio.run(build_model_request(manifest, agent, project_root=resolve_cli_project_root(project_root)))
    except AbtError as exc:
        error(str(exc))
        return exc.exit_code
    plain(render_model_request(preview))
    return 0


@click.command(
    "compile",
    help=(
        "Parse agents, validate DAG, write manifest.json and target/compiled/<project>/ (dbt-style). "
        "Optional -s resolves only context for that agent and its subagents (dbt compile --select style). "
        "Prompt files under prompts/ never narrow compile scope."
    ),
    epilog="Examples:\n\n  abt compile\n\n  abt compile -s my_agent",
)
@click.option(
    "-s",
    "--select",
    "compile_selector",
    default=None,
    help=(
        "Optional agent name, same as 'abt run -s AGENT' — compiles that agent plus its full "
        "'subagents:' tool-delegation tree. Limits which agents expand context."
    ),
)
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option("--target", default=None, help=TARGET_OPTION_HELP)
@click.option("--profiles-dir", default=None, help=PROFILES_DIR_OPTION_HELP)
@final_response_options
@click.option(
    "--no-manifest",
    is_flag=True,
    default=False,
    help="Validate only; skip writing target/manifest.json and target/compiled/",
)
@click.option(
    "--show-request",
    "show_request",
    default=None,
    metavar="AGENT",
    help=(
        "After compiling, print the model request AGENT sends: system blocks, tool schemas, first user turn "
        "and the middleware stack with where each entry came from. Built by the real runtime with a recording "
        "model, so no model call happens."
    ),
)
@template_vars_option
@quiet_progress_options
@flags_click_options_for("compile")
def _compile(
    compile_selector: str | None,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    lazy: bool | None,
    debug: bool | None,
    final_response: bool,
    no_manifest: bool,
    vars_raw: str | None,
    live_compile: bool | None,
    quiet: bool,
    no_progress: bool,
    no_partial_parse: bool,
    stateless: bool,
    show_request: str | None,
) -> None:
    cli_overrides = build_cli_flag_overrides(
        command="compile",
        stateless=stateless,
        lazy=lazy,
        no_partial_parse=no_partial_parse,
        live_compile=live_compile,
        debug=debug,
    )
    prepare_cli_logging(
        project_root=project_root,
        command="compile",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc
    with cli_stateless_scope(
        project_root=project_root,
        workspace=None,
        command="compile",
        cli_overrides=cli_overrides,
    ) as exec_workspace:
        live = effective_live_compile(live_compile)
        from abt.contracts.flags import get_invocation_flags

        flags = get_invocation_flags()
        stateless = flags.stateless if flags is not None else False
        with _cli_file_log_capture(_resolve_workspace_base(project_root, exec_workspace)):
            code = _compile_command(
                project_root,
                target=target,
                profiles_dir=profiles_dir,
                no_manifest=no_manifest,
                cli_template_vars=cli_vars,
                compile_selector=compile_selector,
                lazy=lazy,
                live=live,
                no_partial_parse=no_partial_parse,
                debug=effective_debug(debug),
                final_response=final_response,
                quiet=quiet,
                no_progress=no_progress,
                stateless=stateless,
                exec_workspace=exec_workspace,
                show_request=show_request,
            )
    raise SystemExit(code)
