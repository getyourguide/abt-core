"""``abt create`` — generate agent/source/exposure/test files from a prompt."""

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
from abt.commands.create import create_from_prompt
from abt.commands.scaffold import DEFAULT_MAX_ATTEMPTS, DEFAULT_TIMEOUT_SECONDS
from abt.project_root import resolve_project_root

_confirm = confirm_prompt("Create these files")


@click.command(
    "create",
    help=(
        "Generate agent/source/exposure/test files from a natural-language prompt (LLM-assisted). The plan is "
        "built and compiled in a copy of the project; the full diff is shown before anything is written. "
        "Pass --auto-approve to skip the review."
    ),
)
@click.option("-p", "--prompt", "prompt", required=True, help="What to build, in plain language.")
@click.option("--no-prompt", is_flag=True, default=False, help="Skip prompts/ — reuse an existing prompt stem.")
@click.option("--no-test", is_flag=True, default=False, help="Skip tests/ — no test suite.")
@click.option("--auto-approve", is_flag=True, default=False, help="Create without asking for confirmation.")
@click.option(
    "--no-questions",
    is_flag=True,
    default=False,
    help="Don't let the model ask a clarifying question for an ambiguous prompt — it must make its "
    "best reasonable assumption instead. Use for non-interactive/CI invocations.",
)
@click.option(
    "--allow-python",
    is_flag=True,
    default=False,
    help="Let the plan write Python files (*.py), which run during validation. Off by default; only opt in when "
    "no existing or built-in type covers the need.",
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
def _create_cmd(
    prompt: str,
    no_prompt: bool,
    no_test: bool,
    auto_approve: bool,
    no_questions: bool,
    allow_python: bool,
    max_attempts: int,
    timeout_seconds: float,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
) -> None:
    require_review_or_auto_approve(auto_approve, command="create")
    cli_overrides = build_cli_flag_overrides(command="create")
    prepare_cli_logging(project_root=project_root, command="create", final_response=False, cli_overrides=cli_overrides)
    setup_cli_reporter(
        project_root=project_root,
        command="create",
        cli_overrides=cli_overrides,
        final_response=False,
        quiet=False,
        no_progress=False,
    )
    skip_dirs = frozenset(
        {
            *(["prompts"] if no_prompt else []),
            *(["tests"] if no_test else []),
        }
    )
    result = asyncio.run(
        create_from_prompt(
            project_root,
            prompt,
            confirm=None if auto_approve else _confirm,
            auto_approve=auto_approve,
            ask=question_callback(no_questions),
            target=target,
            profiles_dir=profiles_dir,
            max_attempts=max_attempts,
            timeout_seconds=timeout_seconds,
            skip_dirs=skip_dirs,
            allow_python=allow_python,
        )
    )
    if not result.applied:
        info("Aborted — no files created. Your project was not changed.")
        return
    root = resolve_project_root(project_root)
    header(f"Created {plural(len(result.written), 'file')}:")
    for path in result.written:
        plain(f"  + {path.relative_to(root.resolve())}")
    if summary := short_summary(result.summary):
        info(summary)
    report_usage(result, max_attempts=max_attempts)
    next_step(result.written, root)
