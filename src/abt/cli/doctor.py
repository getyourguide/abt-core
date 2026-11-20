"""Doctor command — static and optional LLM health checks."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import NoReturn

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
from abt.cli._reporter import cli_reporter_from_flags
from abt.cli._ui import error, info, plain
from abt.commands.doctor import doctor_project
from abt.commands.flags import effective_debug, effective_live_compile
from abt.doctor.baseline import BaselineKey, load_baseline, write_baseline
from abt.doctor.models import DoctorReport
from abt.doctor.reporter import render_doctor_json, render_doctor_text, render_skipped_note
from abt.doctor.static_rules import MODEL_AWARE_RULES
from abt.exceptions import AbtError, CompilationError
from abt.infra.terminal_style import use_color
from abt.profiles._context import active_profile_or_none


def _load_gate_baseline(
    fail_on: str | None, baseline_path: str | None, write_baseline_path: str | None
) -> frozenset[BaselineKey]:
    """Validate the baseline flags and read the baseline before compiling or calling a model.

    A bad flag combination or baseline file must fail fast: it must not cost a ``--deep`` run.
    """
    if baseline_path and not fail_on:
        raise AbtError("--baseline only affects --fail-on; pass both.", code="E_CLI_USAGE")
    if baseline_path and write_baseline_path:
        raise AbtError("--baseline and --write-baseline are separate steps; pass one.", code="E_CLI_USAGE")
    if not baseline_path:
        return frozenset()
    try:
        return load_baseline(Path(baseline_path))
    except ValueError as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc


def _finish(
    report: DoctorReport,
    *,
    output_format: str,
    show_suppressed: bool,
    fail_on: str | None,
    baselined: frozenset[BaselineKey],
    baseline_path: str | None,
    write_baseline_path: str | None,
) -> NoReturn:
    """Print the report, then exit.

    Exit 1 when the project could not be fully checked (an agent could not be checked, or no agent checked), whatever
    ``--fail-on`` says; otherwise 0, or 1 when ``--fail-on`` finds a finding that is not baselined.
    """
    skipped = MODEL_AWARE_RULES if active_profile_or_none() is None else ()
    if output_format == "json":
        plain(render_doctor_json(report, skipped_rules=skipped))
    else:
        plain(render_doctor_text(report, color=use_color(sys.stdout), show_suppressed=show_suppressed))
        if skipped:
            plain(render_skipped_note(skipped))
    if report.incomplete:
        if report.unchecked_agents:
            error("doctor could not check some agents; set the environment variables named above and re-run.")
        if not report.unchecked_agents:
            error("doctor found no agents to check; add agent files under agents/.")
        raise SystemExit(1)
    if write_baseline_path:
        recorded = write_baseline(report, Path(write_baseline_path))
        info(f"Recorded {recorded} finding(s) in {write_baseline_path}.", err=True)
        raise SystemExit(0)
    # Advisory unless the caller opts into a CI gate with --fail-on (see docs/doctor.md).
    gated = report.count_at_or_above(fail_on, baselined=baselined) if fail_on else 0
    if not gated:
        raise SystemExit(0)
    if baseline_path:
        known = report.count_at_or_above(fail_on) - gated
        error(f"{gated} new finding(s) at or above --fail-on {fail_on} ({known} baselined).")
    else:
        error(f"{gated} finding(s) at or above --fail-on {fail_on}.")
    raise SystemExit(1)


@click.command("doctor", help="Check agents for common problems.")
@click.option(
    "-s",
    "--select",
    "agent_selector",
    default=None,
    help="Optional agent name; same narrowing as `abt compile -s`.",
)
@click.option(
    "--deep",
    is_flag=True,
    default=False,
    help="Run LLM prompt review using judge_model_id from abt.yaml (incurs model cost).",
)
@click.option(
    "--tag",
    default=None,
    help="Only check agents that include this tag in frontmatter.",
)
@click.option(
    "--show-suppressed",
    "show_suppressed",
    is_flag=True,
    default=False,
    help="Also list the findings that doctor.disable muted. --format json always includes them.",
)
@click.option(
    "--fail-on",
    "fail_on",
    type=click.Choice(["error", "warning"]),
    default=None,
    help="Exit 1 when any finding is at this severity or worse (for CI). Default: always exit 0.",
)
@click.option(
    "--baseline",
    "baseline_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="With --fail-on: only gate on findings missing from this file (see --write-baseline).",
)
@click.option(
    "--write-baseline",
    "write_baseline_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Record the current findings in this file and exit 0, so --baseline can gate only new ones.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Report format. json prints findings only, for CI tooling.",
)
@common_project_options
@final_response_options
@template_vars_option
@quiet_progress_options
@flags_click_options_for("doctor")
def _doctor_cmd(
    agent_selector: str | None,
    deep: bool,
    tag: str | None,
    show_suppressed: bool,
    fail_on: str | None,
    baseline_path: str | None,
    write_baseline_path: str | None,
    output_format: str,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
    lazy: bool | None,
    debug: bool | None,
    final_response: bool,
    vars_raw: str | None,
    quiet: bool,
    no_progress: bool,
    no_partial_parse: bool,
    live_compile: bool | None,
) -> None:
    cli_overrides = build_cli_flag_overrides(
        command="doctor",
        lazy=lazy,
        no_partial_parse=no_partial_parse,
        live_compile=live_compile,
        debug=debug,
    )
    prepare_cli_logging(
        project_root=project_root,
        command="doctor",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    baselined = _load_gate_baseline(fail_on, baseline_path, write_baseline_path)

    workspace_base = _resolve_workspace_base(project_root, workspace)
    scope_debug = effective_debug(None, project_root=project_root, command="doctor", cli=cli_overrides)
    if not scope_debug:
        cli_reporter_from_flags(
            debug=scope_debug,
            final_response=final_response,
            quiet=quiet,
            no_progress=no_progress,
        )
    with cli_invocation_scope(project_root=project_root, command="doctor", cli_overrides=cli_overrides):
        live = effective_live_compile(live_compile)
        with _cli_file_log_capture(workspace_base):
            try:
                with bootstrap_project(
                    project_root=project_root,
                    workspace=workspace,
                    target=target,
                    profiles_dir=profiles_dir,
                    cli_template_vars=cli_vars,
                    compile_selector=agent_selector,
                    lazy_context=lazy,
                    live=live,
                    no_partial_parse=no_partial_parse,
                ) as bootstrap:
                    manifest = bootstrap.manifest
                    root = bootstrap.root
            except AbtError:
                raise
            except (ValueError, RuntimeError) as exc:
                raise CompilationError(str(exc), exit_code=1) from exc

            if deep and active_profile_or_none() is None:
                raise AbtError(
                    "--deep needs a model profile, but none is active: no profiles.yaml was found or it has no "
                    "profile matching `profile:` in abt.yaml.",
                    code="E_NO_PROFILE",
                    hint="Run `abt init` to scaffold one, or pass --profiles-dir.",
                    exit_code=1,
                )

            try:
                report = asyncio.run(
                    doctor_project(
                        root,
                        manifest,
                        deep=deep,
                        filter_tag=tag,
                    )
                )
            except Exception as exc:
                error(str(exc))
                raise SystemExit(1) from exc

            # The report is doctor's only output, so --final-response (which only silences
            # progress) must still print it.
            _finish(
                report,
                output_format=output_format,
                show_suppressed=show_suppressed,
                fail_on=fail_on,
                baselined=baselined,
                baseline_path=baseline_path,
                write_baseline_path=write_baseline_path,
            )
