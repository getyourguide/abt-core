"""``abt modify`` — change existing agent/source/exposure/test files from a prompt."""

from __future__ import annotations

import asyncio

import rich_click as click

from abt.cli._flags import build_cli_flag_overrides, prepare_cli_logging
from abt.cli._options import PROFILES_DIR_OPTION_HELP, PROJECT_ROOT_OPTION_HELP, TARGET_OPTION_HELP
from abt.cli._reporter import setup_cli_reporter
from abt.cli._scaffold_prompts import (
    confirm_prompt,
    next_step,
    plural,
    question_callback,
    report_usage,
    require_review_or_auto_approve,
    short_summary,
)
from abt.cli._ui import header, info, plain
from abt.commands.modify import modify_from_prompt
from abt.commands.scaffold import DEFAULT_MAX_ATTEMPTS, DEFAULT_TIMEOUT_SECONDS
from abt.project_root import resolve_project_root

_confirm = confirm_prompt("Apply these changes")


@click.command(
    "modify",
    help=(
        "Change existing agent/source/exposure/test files from a natural-language prompt (LLM-assisted). "
        "Existing files change only through exact-text edits, and the plan is compiled in a copy of the project "
        "first. The full diff is shown before anything is written. Pass --auto-approve to skip the review."
    ),
)
@click.option("-p", "--prompt", "prompt", required=True, help="What to change, in plain language.")
@click.option("--auto-approve", is_flag=True, default=False, help="Apply without asking for confirmation.")
@click.option(
    "--allow-python",
    is_flag=True,
    default=False,
    help="Let the plan write Python files (*.py), which run during validation. Off by default; only opt in when "
    "no existing or built-in type covers the need.",
)
@click.option(
    "--no-questions",
    is_flag=True,
    default=False,
    help="Don't let the model ask a clarifying question for an ambiguous prompt — it must make its "
    "best reasonable assumption instead. Use for non-interactive/CI invocations.",
)
@click.option(
    "--max-attempts",
    type=click.IntRange(min=1),
    default=DEFAULT_MAX_ATTEMPTS,
    show_default=True,
    help="Plan-and-compile attempts before giving up.",
)
@click.option(
    "--timeout",
    "timeout_seconds",
    type=click.FloatRange(min=0, min_open=True),
    default=DEFAULT_TIMEOUT_SECONDS,
    show_default=True,
    help="Model seconds allowed per attempt. Time spent answering a clarifying question doesn't count.",
)
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option("--target", default=None, help=TARGET_OPTION_HELP)
@click.option("--profiles-dir", default=None, help=PROFILES_DIR_OPTION_HELP)
def _modify_cmd(
    prompt: str,
    auto_approve: bool,
    allow_python: bool,
    no_questions: bool,
    max_attempts: int,
    timeout_seconds: float,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
) -> None:
    require_review_or_auto_approve(auto_approve, command="modify")
    cli_overrides = build_cli_flag_overrides(command="modify")
    prepare_cli_logging(project_root=project_root, command="modify", final_response=False, cli_overrides=cli_overrides)
    setup_cli_reporter(
        project_root=project_root,
        command="modify",
        cli_overrides=cli_overrides,
        final_response=False,
        quiet=False,
        no_progress=False,
    )
    result = asyncio.run(
        modify_from_prompt(
            project_root,
            prompt,
            confirm=None if auto_approve else _confirm,
            auto_approve=auto_approve,
            ask=question_callback(no_questions),
            target=target,
            profiles_dir=profiles_dir,
            max_attempts=max_attempts,
            timeout_seconds=timeout_seconds,
            allow_python=allow_python,
        )
    )
    if not result.applied:
        info("Aborted — no files changed.")
        return
    root = resolve_project_root(project_root).resolve()
    header(f"Changed {plural(len(result.written), 'file')}:")
    for path in result.overwritten:
        plain(f"  ~ {path.relative_to(root)}")
    for path in result.created:
        plain(f"  + {path.relative_to(root)}")
    if summary := short_summary(result.summary):
        info(summary)
    report_usage(result, max_attempts=max_attempts)
    next_step(result.written, root)
