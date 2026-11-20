"""Discover agents in a ranked list (LLM + manifest descriptions)."""

from __future__ import annotations

import asyncio

import rich_click as click

from abt.bootstrap import bootstrap_project
from abt.cli._flags import build_cli_flag_overrides, cli_invocation_scope, flags_click_options_for, prepare_cli_logging
from abt.cli._logging import _cli_file_log_capture, _resolve_workspace_base
from abt.cli._options import (
    common_project_options,
    final_response_options,
    parse_cli_template_vars,
    quiet_progress_options,
    template_vars_option,
)
from abt.cli._render.discover_render import (
    render_discover_catalog,
    render_discover_catalog_json,
    render_discover_human,
    render_discover_matches_json,
)
from abt.cli._reporter import cli_reporter_from_flags
from abt.cli._ui import error
from abt.commands.discover import discover_unified
from abt.commands.flags import effective_debug, effective_live_compile
from abt.exceptions import AbtError, CompilationError


@click.command(
    "discover",
    context_settings={"help_option_names": ["-h", "--help"]},
    help=("Rank agents for QUERY (profile LLM, manifest descriptions only)."),
)
@click.argument("query", type=str, metavar="QUERY")
@click.option(
    "--top-k",
    type=click.IntRange(1, 15),
    default=6,
    show_default=True,
    help="Maximum suggestions across all types (combined).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print machine-readable JSON (default: styled terminal output).",
)
@click.option(
    "--dry-run",
    "catalog_only",
    is_flag=True,
    default=False,
    help="Print the full agent catalog and exit without calling the model.",
)
@common_project_options
@final_response_options
@template_vars_option
@quiet_progress_options
@flags_click_options_for("discover")
def _discover_cmd(
    query: str,
    top_k: int,
    as_json: bool,
    catalog_only: bool,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
    lazy: bool | None,
    debug: bool | None,
    final_response: bool,
    vars_raw: str | None,
    live_compile: bool | None,
    quiet: bool,
    no_progress: bool,
    no_partial_parse: bool,
) -> None:
    cli_overrides = build_cli_flag_overrides(
        command="discover",
        lazy=lazy,
        no_partial_parse=no_partial_parse,
        live_compile=live_compile,
        debug=debug,
    )
    prepare_cli_logging(
        project_root=project_root,
        command="discover",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    workspace_base = _resolve_workspace_base(project_root, workspace)
    scope_debug = effective_debug(None, project_root=project_root, command="discover", cli=cli_overrides)
    if not scope_debug:
        cli_reporter_from_flags(
            debug=scope_debug,
            final_response=final_response,
            quiet=quiet,
            no_progress=no_progress,
        )
    with cli_invocation_scope(project_root=project_root, command="discover", cli_overrides=cli_overrides):
        live = effective_live_compile(live_compile)
        with _cli_file_log_capture(workspace_base):
            try:
                with bootstrap_project(
                    project_root=project_root,
                    workspace=workspace,
                    target=target,
                    profiles_dir=profiles_dir,
                    cli_template_vars=cli_vars,
                    compile_selector=None,
                    lazy_context=lazy,
                    dry_run=catalog_only,
                    live=live,
                    no_partial_parse=no_partial_parse,
                ) as bootstrap:
                    manifest = bootstrap.manifest
            except AbtError:
                raise
            except (ValueError, RuntimeError) as exc:
                raise CompilationError(str(exc), exit_code=1) from exc

            if catalog_only:
                if as_json:
                    render_discover_catalog_json(manifest)
                else:
                    render_discover_catalog(manifest)
                raise SystemExit(0)

            try:
                matches = asyncio.run(discover_unified(query, manifest, top_k=top_k))
            except Exception as exc:
                error(str(exc))
                raise SystemExit(1) from exc

            if as_json:
                render_discover_matches_json(matches, manifest)
            else:
                render_discover_human(query, matches, manifest)
