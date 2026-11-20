"""Run command: presentation shim over :class:`~abt.runner.AbtRunner`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import rich_click as click

from abt.cli._flags import build_cli_flag_overrides, flags_click_options_for, prepare_cli_logging
from abt.cli._options import (
    checkpoint_options,
    common_project_options,
    dry_run_option,
    final_response_options,
    image_option,
    manifest_file_option,
    merge_cli_mock_sources,
    mock_source_option,
    mock_sources_option,
    parse_cli_template_vars,
    quiet_progress_options,
    template_vars_option,
)
from abt.cli._reporter import setup_cli_reporter
from abt.cli._run_common import emit_cli_agent_run_outcome
from abt.cli._shim import invoke_runner_for_cli, render_dry_run_result, route_auto_query_for_cli
from abt.exceptions import AbtError
from abt.log import get_logger

if TYPE_CHECKING:
    pass

_log = get_logger(__name__)


@click.command(
    "run",
    help=(
        "Run an agent: `abt run -s AGENT -p TEXT`. A bare name always runs its full `subagents:` "
        "tool-delegation tree. `-s` is required unless `--auto` is set; `abt list` shows the agents."
    ),
    epilog=('Examples:\n\n  abt run -s hello -p "What can you do?"\n\n  abt run --auto "…"'),
)
@click.option(
    "-s",
    "--select",
    "agent_selector",
    default=None,
    help="Agent to run (required unless --auto), e.g. `abt run -s escalate -p ...`.",
)
@click.option(
    "-p",
    "--prompt",
    "user_text",
    default="",
    help=(
        "User message for the agent: literal task text, or the unique basename of a "
        "`prompts/**/*.md` entry to expand (a value containing '/' is always literal text)."
    ),
)
@mock_sources_option
@mock_source_option
@image_option
@click.option(
    "--context",
    "context_file",
    default=None,
    help="Path to a text file merged in as extra thread context.",
)
@common_project_options
@final_response_options
@click.option(
    "--show-llm-output/--no-show-llm-output",
    default=True,
    help="Print LLM response text in terminal (on by default).",
)
@template_vars_option
@click.option(
    "--auto",
    "auto_query",
    default=None,
    help=(
        "Natural-language task: compile the full project, call a fast routing model, "
        "then run the chosen agent (same text is used as the run prompt). "
        "Mutually exclusive with -s/--select."
    ),
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    default=False,
    help="Auto-approve all tool-call confirmations and skip interactive routing confirmation (--auto).",
)
@click.option(
    "--fail-on-handler-error/--no-fail-on-handler-error",
    "fail_on_handler_error",
    default=None,
    help=(
        "Escalate the first failed lifecycle handler to a run failure. "
        "Overrides ABT_HANDLERS_FAIL_FAST and abt.yaml `config.handlers.fail_fast`."
    ),
)
@dry_run_option
@quiet_progress_options
@manifest_file_option
@flags_click_options_for("run")
@checkpoint_options
def _run(
    agent_selector: str | None,
    user_text: str,
    mock_sources_raw: str | None,
    mock_source_pairs: tuple[str, ...],
    image_paths: tuple[str, ...],
    context_file: str | None,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
    lazy: bool | None,
    debug: bool | None,
    final_response: bool,
    show_llm_output: bool,
    vars_raw: str | None,
    auto_query: str | None,
    yes: bool,
    fail_on_handler_error: bool | None,
    live_compile: bool | None,
    quiet: bool,
    no_progress: bool,
    no_partial_parse: bool,
    dry_run: bool,
    manifest_file: str | None,
    checkpoint_backend: str | None,
    checkpoint_thread_id: str | None,
    checkpoint_ephemeral: bool,
    stateless: bool,
    artifact_dir: str | None,
) -> None:
    cli_overrides = build_cli_flag_overrides(
        command="run",
        stateless=stateless,
        artifact_dir=artifact_dir,
        lazy=lazy,
        no_partial_parse=no_partial_parse,
        live_compile=live_compile,
        debug=debug,
    )
    prepare_cli_logging(
        project_root=project_root,
        command="run",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    agent_raw = (agent_selector or "").strip()
    text_raw = (user_text or "").strip()
    auto_raw = (auto_query or "").strip()
    if auto_query is not None and not auto_raw:
        raise AbtError("--auto requires a non-empty query string.", code="E_CLI_USAGE")
    if auto_raw and agent_raw:
        raise AbtError("Use either --auto or -s/--select, not both.", code="E_CLI_USAGE")
    if dry_run and auto_raw:
        raise AbtError(
            "--dry-run cannot be combined with --auto (routing uses an LLM call).",
            code="E_CLI_USAGE",
        )
    # No early ``-p``-required guard here — ``-p`` is always required for a bare ``abt run``,
    # but that check needs the compiled manifest, so it happens once it's available, in
    # ``resolve_agent_prompt_for_run``.
    if dry_run and not auto_raw and not agent_raw:
        raise AbtError(
            'Usage: abt run -s AGENT -p TEXT --dry-run  |  abt run --auto "…"',
            code="E_CLI_USAGE",
        )
    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc
    try:
        mock_sources = merge_cli_mock_sources(mock_sources_raw, mock_source_pairs)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    setup_cli_reporter(
        project_root=project_root,
        command="run",
        cli_overrides=cli_overrides,
        final_response=final_response,
        quiet=quiet,
        no_progress=no_progress,
    )

    if not auto_raw and not agent_raw:
        raise AbtError("Missing -s/--select AGENT (or --auto). `abt list` shows the agents.", code="E_CLI_USAGE")

    manifest = None
    if manifest_file is not None:
        from abt.commands.manifest_file import load_manifest_file

        manifest, _, _, _ = load_manifest_file(
            manifest_file,
            project_root,
            target=target,
            profiles_dir=profiles_dir,
            cli_vars=cli_vars,
        )

    effective_agent = agent_raw
    effective_text = text_raw
    if auto_raw:
        # Routes over the same manifest the execution step uses (compiled
        # once here, or loaded from --manifest) — never compiled twice.
        effective_agent, manifest = route_auto_query_for_cli(
            auto_raw,
            command="run",
            project_root=project_root,
            target=target,
            profiles_dir=profiles_dir,
            cli_vars=cli_vars,
            yes=yes,
            manifest=manifest,
            lazy=lazy,
            live_compile=live_compile,
            no_partial_parse=no_partial_parse,
            debug=debug,
        )
        effective_text = auto_raw

    images = None
    if image_paths:
        from abt.infra.llm.image_support import load_image_files

        try:
            images = load_image_files(list(image_paths))
        except ValueError as exc:
            raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    res = invoke_runner_for_cli(
        "run",
        project_root=project_root,
        manifest=manifest,
        select=effective_agent,
        prompt=effective_text,
        context_file=context_file,
        target=target,
        profiles_dir=profiles_dir,
        workspace=workspace,
        vars=cli_vars,
        final_response=final_response,
        show_llm_output=show_llm_output,
        dry_run=dry_run,
        mock_sources=mock_sources,
        stateless=stateless,
        artifact_dir=artifact_dir,
        checkpoint_backend=checkpoint_backend,
        checkpoint_thread_id=checkpoint_thread_id,
        checkpoint_ephemeral=checkpoint_ephemeral,
        auto_approve_tools=yes,
        fail_on_handler_error=fail_on_handler_error,
        lazy=lazy,
        quiet=quiet,
        no_progress=no_progress,
        live_compile=live_compile,
        no_partial_parse=no_partial_parse,
        prompt_as_literal=bool(auto_raw),
        images=images,
        debug=debug,
    )
    if dry_run:
        render_dry_run_result(res)
    code = emit_cli_agent_run_outcome(res.result, final_response=final_response)
    raise SystemExit(code)
