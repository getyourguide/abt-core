"""Review, question and report helpers shared by ``abt create`` and ``abt modify``."""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import rich_click as click
import yaml

from abt.cli._ui import info, plain, step
from abt.commands.scaffold import ScaffoldResult
from abt.infra.terminal_style import styled, use_color

#: ``{{ var('name', 'default') }}`` in a prompt file: the name is what the user passes with ``--vars``.
_PROMPT_VAR = re.compile(r"\{\{\s*var\(\s*['\"]([A-Za-z_]\w*)['\"]")

_STYLES: dict[str, dict[str, Any]] = {
    "header": {"bold": True},
    "hunk": {"fg": "cyan"},
    "add": {"fg": "green"},
    "del": {"fg": "red"},
}


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def require_review_or_auto_approve(auto_approve: bool, *, command: str) -> None:
    """Refuse before any model call when nobody could review the changes.

    Without a terminal, a confirmation prompt would read end-of-file and abort after the model has already
    done its work. Failing up front says what to pass instead.
    """
    if auto_approve or sys.stdin.isatty():
        return
    raise click.UsageError(
        f"abt {command} shows the changes for review, which needs a terminal. "
        "Pass --auto-approve to apply without review (CI, scripts)."
    )


def _line_kind(line: str, *, block_start: bool, in_new_file: bool) -> str | None:
    if (block_start and line.startswith(("+ ", "~ "))) or line.startswith(("+++ ", "--- ")):
        return "header"
    if line.startswith("@@"):
        return "hunk"
    if line.startswith("+") or (in_new_file and line.startswith("    ")):
        return "add"
    return "del" if line.startswith("-") else None


def _color_summary(summary: str) -> str:
    """Bold file headers, green additions, red removals. Unchanged when color is off."""
    if not use_color():
        return summary
    lines: list[str] = []
    block_start, in_new_file = True, False
    for line in summary.splitlines():
        kind = _line_kind(line, block_start=block_start, in_new_file=in_new_file)
        if kind == "header" and block_start:
            in_new_file = line.startswith("+ ") and line.endswith("(new)")
        elif not line.strip():
            in_new_file = False
        lines.append(styled(line, use_c=True, **_STYLES[kind]) if kind else line)
        block_start = not line.strip()
    return "\n".join(lines)


def confirm_prompt(verb: str) -> Callable[[str], bool]:
    """Build a *confirm* callback: show the whole change, then ask ``<verb>?`` right under it.

    No pager. A pager clears the diff when it closes, which leaves the question with nothing above it to decide on.
    """

    def _confirm(summary: str) -> bool:
        plain("")
        plain(_color_summary(summary))
        plain("")
        if summary.count("\n") + 1 > shutil.get_terminal_size().lines - 2:
            plain(summary.splitlines()[0])  # the count line has scrolled away; say it again above the question
        return click.confirm(f"{verb}?", default=False)

    return _confirm


def ask_prompt(question: str) -> str:
    """Default *ask* callback: show the model's clarifying question, read a line back."""
    plain("")
    return str(click.prompt(question, default="", show_default=False))


def question_callback(no_questions: bool) -> Callable[[str], str] | None:
    """The *ask* callback, or ``None`` when no one can answer: ``--no-questions``, or no terminal.

    A prompt without a terminal would read end-of-file and abort the run after the model had already
    done its work, so the model is told to assume instead.
    """
    return None if no_questions or not sys.stdin.isatty() else ask_prompt


def report_usage(result: ScaffoldResult, *, max_attempts: int) -> None:
    """One line on what the call cost: model calls, tokens, and how many attempts it took."""
    usage = result.usage
    tokens = (
        f", {usage.input_tokens} input / {usage.output_tokens} output tokens"
        if usage.input_tokens or usage.output_tokens
        else ""
    )
    info(f"Model usage: {usage.calls} calls{tokens}; attempt {result.attempts} of {max_attempts}.")


def short_summary(text: str, *, limit: int = 240) -> str:
    """The first paragraph of the model's summary on one line, without markdown emphasis."""
    first = next((p for p in text.strip().split("\n\n") if p.strip()), "")
    flat = " ".join(first.replace("**", "").split())
    return flat if len(flat) <= limit else flat[:limit].rsplit(" ", 1)[0] + "…"


def _strings(node: Any) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def _workflow_prompt_vars(root: Path, workflow: Path) -> list[str]:
    """Variables the workflow's prompt nodes read with ``var('name', ...)``, in order of appearance.

    A workflow that starts with a prompt node takes its input from those variables, not from ``-p``, so the
    command we suggest has to name them or the first run quietly uses the defaults.
    """
    try:
        config = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(config, dict):
        return []
    names: list[str] = []
    for node in dict.fromkeys(_strings(config.get("edges") or config.get("steps") or [])):
        prompt = root / "prompts" / f"{node}.md"
        if prompt.is_file():
            with suppress(OSError):
                names += _PROMPT_VAR.findall(prompt.read_text(encoding="utf-8"))
    return list(dict.fromkeys(names))


def _dispatch_command(root: Path, workflow: Path) -> str:
    names = _workflow_prompt_vars(root, workflow)
    given = " --vars '{" + ", ".join(f'{n}: "<{n}>"' for n in names) + "}'" if names else ""
    return f"abt dispatch -s {workflow.stem}{given}"


def next_step(paths: Sequence[Path], root: Path) -> None:
    """Suggest a command that runs what was just written, ready to paste.

    A workflow wins over its agents. An agent needs a message (``-p``), and a workflow needs the variables its
    prompt nodes read, so both are spelled out.
    """
    base = root.resolve()
    workflows = sorted(p for p in paths if p.parent == base / "workflows" and p.suffix == ".yaml")
    agents = sorted(p.stem for p in paths if p.parent == base / "agents" and p.suffix == ".md")
    if workflows:
        commands = [_dispatch_command(base, wf) for wf in workflows[:2]]
    else:
        commands = [f'abt run -s {name} -p "<your message>"' for name in agents[:2]]
    if not commands:
        step(
            'Run an agent with `abt run -s <agent> -p "<your message>"`, or a workflow with `abt dispatch -s <workflow>`.'
        )
        return
    for command in commands:
        step(f"Try it: {command}")


__all__ = [
    "ask_prompt",
    "confirm_prompt",
    "next_step",
    "plural",
    "question_callback",
    "report_usage",
    "require_review_or_auto_approve",
    "short_summary",
]
