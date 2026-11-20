"""Test command: presentation shim over :class:`~abt.runner.AbtRunner`."""

from __future__ import annotations

import rich_click as click

from abt.cli._flags import build_cli_flag_overrides, flags_click_options_for, prepare_cli_logging
from abt.cli._options import (
    common_project_options,
    dry_run_option,
    final_response_options,
    parse_cli_template_vars,
    quiet_progress_options,
    template_vars_option,
)
from abt.cli._reporter import setup_cli_reporter
from abt.cli._shim import invoke_runner_for_cli, render_dry_run_result
from abt.exceptions import AbtError


@click.command(
    "test",
    help="Run YAML test suites (LLM-as-judge). Narrow with -s/--select, -n/--name, or --only-agent, or omit for all tests.",
    epilog="Examples:\n\n  abt test\n\n  abt test -s my_agent -n schema_samba_check",
)
@click.option(
    "--only-agent",
    "only_agent",
    default=None,
    help="Run only this agent's own test suite; its subagents stay wired. Mutually exclusive with -s/--select and -n/--name.",
)
@click.option(
    "-s",
    "--select",
    "agent_selector",
    default=None,
    help=(
        "Optional agent name (same narrowing idea as abt run -s AGENT). "
        "If omitted (and no --only-agent), runs all repo tests."
    ),
)
@click.option(
    "-n",
    "--name",
    "test_name",
    default=None,
    help=(
        "Run only the test case or singular test with this exact name. Bypasses agent-filter "
        "rules for singular tests. Mutually exclusive with --only-agent."
    ),
)
@common_project_options
@final_response_options
@template_vars_option
@dry_run_option
@quiet_progress_options
@flags_click_options_for("test")
def _test_cmd(
    only_agent: str | None,
    agent_selector: str | None,
    test_name: str | None,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
    lazy: bool | None,
    fail_fast: bool,
    debug: bool | None,
    final_response: bool,
    vars_raw: str | None,
    live_compile: bool | None,
    quiet: bool,
    no_progress: bool,
    no_partial_parse: bool,
    dry_run: bool,
) -> None:
    cli_overrides = build_cli_flag_overrides(
        command="test",
        lazy=lazy,
        no_partial_parse=no_partial_parse,
        fail_fast=fail_fast,
        live_compile=live_compile,
        debug=debug,
    )
    prepare_cli_logging(
        project_root=project_root,
        command="test",
        final_response=final_response,
        cli_overrides=cli_overrides,
    )
    pl_raw = (only_agent or "").strip()
    tn_raw = (test_name or "").strip() or None
    if pl_raw and agent_selector:
        raise AbtError("use either --only-agent or -s/--select, not both.", code="E_CLI_USAGE")
    if pl_raw and tn_raw:
        raise AbtError("use either --only-agent or -n/--name, not both.", code="E_CLI_USAGE")
    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    setup_cli_reporter(
        project_root=project_root,
        command="test",
        cli_overrides=cli_overrides,
        final_response=final_response,
        quiet=quiet,
        no_progress=no_progress,
    )

    res = invoke_runner_for_cli(
        "test",
        project_root=project_root,
        select=agent_selector,
        only_agent=pl_raw or None,
        test_name=tn_raw,
        target=target,
        profiles_dir=profiles_dir,
        workspace=workspace,
        vars=cli_vars,
        fail_fast=fail_fast,
        final_response=final_response,
        dry_run=dry_run,
        lazy=lazy,
        quiet=quiet,
        no_progress=no_progress,
        live_compile=live_compile,
        no_partial_parse=no_partial_parse,
        debug=debug,
    )
    if dry_run:
        render_dry_run_result(res)
    elif tn_raw and not res.result:
        # An empty selection is a green no-op for -s, but a named test that matches nothing is
        # a typo; exiting 0 would let a CI gate pass without running anything.
        raise AbtError(f"no test named {tn_raw!r} matched. Run with --dry-run to list the tests.", code="E_CLI_USAGE")

    from abt.cli._run_common import render_test_outcome

    raise SystemExit(render_test_outcome(res.result, final_response=final_response))
