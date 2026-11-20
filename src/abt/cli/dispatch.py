"""Dispatch command: presentation shim over :class:`~abt.runner.AbtRunner`."""

from __future__ import annotations

from pathlib import Path

import rich_click as click

from abt.cli._flags import build_cli_flag_overrides, flags_click_options_for, prepare_cli_logging
from abt.cli._options import (
    checkpoint_options,
    common_project_options,
    dispatch_skip_options,
    final_response_options,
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
from abt.cli._shim import invoke_runner_for_cli
from abt.cli._ui import plain
from abt.exceptions import AbtError


@click.command(
    "dispatch",
    help=(
        "Run a workflow: `abt dispatch -s WORKFLOW` (`workflows/*.yaml`). "
        "Sources are fetched, each node's turn runs following the workflow's declared topology, "
        "then exposures are dispatched. `-s` is required and takes a workflow name only. For a single "
        "agent in isolation use `abt run -s AGENT`."
    ),
    epilog=(
        "Examples:\n\n"
        "  abt dispatch -s nightly_digest\n\n"
        "  abt dispatch -s support_ticket -p 'ticket #123'\n\n"
        "  abt dispatch -s incident_severity --skip-exposures"
    ),
)
@click.option(
    "-s",
    "--select",
    "workflow_selector",
    default=None,
    help="Workflow to dispatch (required), e.g. `abt dispatch -s incident_severity`.",
)
@click.option(
    "-p",
    "--prompt",
    "prompt_override",
    default=None,
    help="Override the first compiled prompt for this run only.",
)
@click.option(
    "--expose",
    "expose_raw",
    default=None,
    help="Ad-hoc exposure route type:value (e.g. slack:C123 or webhook:https://host/hook).",
)
@click.option(
    "--exposure-plan",
    "exposure_plan",
    is_flag=True,
    default=False,
    help=(
        "Run for real, but record agent-grain exposures instead of firing them; prints the "
        "node -> exposure plan. Not static analysis: conditional edges genuinely evaluate, "
        "only dispatch is swapped for a recorder."
    ),
)
@mock_sources_option
@mock_source_option
@dispatch_skip_options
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
@click.option(
    "--bypass-approvals",
    "bypass_approvals",
    default=None,
    type=click.Choice(["approve", "deny"], case_sensitive=False),
    help=(
        "Bypass external-approval checks for this run. "
        "`approve` auto-approves all gated tool calls; `deny` auto-denies. "
        "Emits a loud WARNING banner. Takes precedence over agent/project config."
    ),
)
@click.option(
    "--approval-thread-id",
    "approval_thread_id",
    default=None,
    help=(
        "Stable thread identity for external-approval tracking. "
        "Defaults to the checkpoint thread_id or `<agent>::dispatch`. "
        "Use `--thread-id` to share the same ID as the checkpoint."
    ),
)
@template_vars_option
@quiet_progress_options
@manifest_file_option
@flags_click_options_for("dispatch")
@checkpoint_options
def _dispatch_cmd(
    workflow_selector: str | None,
    prompt_override: str | None,
    skip_sources: bool,
    skip_exposures: bool,
    skip_transformers: bool,
    skip_retrievers: bool,
    expose_raw: str | None,
    exposure_plan: bool,
    mock_sources_raw: str | None,
    mock_source_pairs: tuple[str, ...],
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
    live_compile: bool | None,
    quiet: bool,
    no_progress: bool,
    no_partial_parse: bool,
    manifest_file: str | None,
    checkpoint_backend: str | None,
    checkpoint_thread_id: str | None,
    checkpoint_ephemeral: bool,
    bypass_approvals: str | None,
    approval_thread_id: str | None,
    stateless: bool,
    artifact_dir: str | None,
) -> None:
    cli_overrides = build_cli_flag_overrides(
        command="dispatch",
        stateless=stateless,
        artifact_dir=artifact_dir,
        lazy=lazy,
        no_partial_parse=no_partial_parse,
        live_compile=live_compile,
        debug=debug,
    )
    prepare_cli_logging(
        project_root=project_root,
        command="dispatch",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    wf_raw = (workflow_selector or "").strip()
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
        command="dispatch",
        cli_overrides=cli_overrides,
        final_response=final_response,
        quiet=quiet,
        no_progress=no_progress,
    )

    if not wf_raw:
        raise AbtError("Missing -s/--select WORKFLOW.", code="E_CLI_USAGE")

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

    if wf_raw.lower().startswith("tag:"):
        from abt.commands.list import compile_for_listing, resolve_tag_entrypoints

        if manifest is None:
            _, manifest = compile_for_listing(
                project_root,
                target=target,
                profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
                cli_vars=cli_vars,
            )
        try:
            names = resolve_tag_entrypoints(manifest, wf_raw[4:].strip())
        except ValueError as exc:
            raise AbtError(str(exc), code="E_CLI_USAGE") from exc
        exit_code = 0
        for name in names:
            plain(f"\n== dispatch {name} (tag:{wf_raw[4:].strip()}) ==")
            res = invoke_runner_for_cli(
                "dispatch",
                project_root=project_root,
                manifest=manifest,
                select=name,
                prompt=prompt_override or "",
                context_file=context_file,
                target=target,
                profiles_dir=profiles_dir,
                workspace=workspace,
                vars=cli_vars,
                final_response=final_response,
                show_llm_output=show_llm_output,
                skip_sources=skip_sources,
                skip_exposures=skip_exposures,
                skip_transformers=skip_transformers,
                skip_retrievers=skip_retrievers,
                mock_sources=mock_sources,
                expose_raw=expose_raw,
                exposure_plan=exposure_plan,
                stateless=stateless,
                artifact_dir=artifact_dir,
                checkpoint_backend=checkpoint_backend,
                checkpoint_thread_id=checkpoint_thread_id,
                checkpoint_ephemeral=checkpoint_ephemeral,
                bypass_approvals=(bypass_approvals or "").lower() or None,
                approval_thread_id=approval_thread_id,
                lazy=lazy,
                quiet=quiet,
                no_progress=no_progress,
                live_compile=live_compile,
                no_partial_parse=no_partial_parse,
                debug=debug,
            )
            run_code = emit_cli_agent_run_outcome(res.result, final_response=final_response)
            exit_code = exit_code or run_code
        raise SystemExit(exit_code)

    res = invoke_runner_for_cli(
        "dispatch",
        project_root=project_root,
        manifest=manifest,
        select=wf_raw,
        prompt=prompt_override or "",
        context_file=context_file,
        target=target,
        profiles_dir=profiles_dir,
        workspace=workspace,
        vars=cli_vars,
        final_response=final_response,
        show_llm_output=show_llm_output,
        skip_sources=skip_sources,
        skip_exposures=skip_exposures,
        skip_transformers=skip_transformers,
        skip_retrievers=skip_retrievers,
        mock_sources=mock_sources,
        expose_raw=expose_raw,
        exposure_plan=exposure_plan,
        stateless=stateless,
        artifact_dir=artifact_dir,
        checkpoint_backend=checkpoint_backend,
        checkpoint_thread_id=checkpoint_thread_id,
        checkpoint_ephemeral=checkpoint_ephemeral,
        bypass_approvals=(bypass_approvals or "").lower() or None,
        approval_thread_id=approval_thread_id,
        lazy=lazy,
        quiet=quiet,
        no_progress=no_progress,
        live_compile=live_compile,
        no_partial_parse=no_partial_parse,
        debug=debug,
    )
    code = emit_cli_agent_run_outcome(res.result, final_response=final_response)
    raise SystemExit(code)
