"""The plan the model returns, and turning it into validated changes in the staged project copy."""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from abt.commands.scaffold.edits import EditError, FileEdit, apply_edits
from abt.commands.scaffold.spec import ScaffoldMode
from abt.commands.scaffold.stage import PlannedChange
from abt.commands.scaffold.tools import safe_relative_target
from abt.exceptions import AbtError


class GeneratedFile(BaseModel):
    """One file to write, relative to the project root."""

    path: str = Field(description="Project-relative path, e.g. 'agents/my-agent.md'")
    content: str


class ScaffoldPlan(BaseModel):
    """Root object for ``with_structured_output`` — the LLM's whole answer."""

    files: list[GeneratedFile] = Field(default_factory=list)
    #: Changes to existing files (``modify`` only). Each edit is an exact-match replacement.
    edits: list[FileEdit] = Field(default_factory=list)
    summary: str = Field(
        default="",
        description="One short sentence saying what you did, or why nothing needs to change. No lists, no markdown.",
    )
    #: Set instead of ``files``/``edits`` when the request is too ambiguous to act on safely
    #: (see :data:`CLARIFYING_QUESTION_RULE`).
    clarifying_question: str = ""


class ScaffoldError(AbtError):
    """A generated plan could not be written or failed to compile (or the call was misused)."""


class NothingToDo(ScaffoldError):
    """The model decided the request needs no change and said why. Retrying would only repeat the answer."""


_PY_REFUSED = (
    "{rel}: Python files run during validation, so abt refuses them unless the user passes --allow-python. "
    "Express the behaviour without Python."
)


def _new_file_problem(target: Path, rel: str, mode: ScaffoldMode, *, allow_python: bool) -> str | None:
    """Why *target* can't be created as a new file, or ``None`` when it can."""
    if target.suffix.lower() == ".py" and not allow_python:
        return _PY_REFUSED.format(rel=rel)
    if target.is_dir():
        return f"Refusing to write over an existing directory: {rel}"
    if target.exists():
        return (
            f"{rel} already exists — abt create never overwrites"
            if not mode.allows_edits
            else f"{rel} already exists — change it with `edits`, not `files`"
        )
    return None


def _edit_problem(target: Path, rel: str, read_paths: set[str], *, allow_python: bool) -> str | None:
    """Why *target* can't be edited right now, or ``None`` when it can."""
    if target.suffix.lower() == ".py" and not allow_python:
        return _PY_REFUSED.format(rel=rel)
    if not target.is_file():
        return f"{rel} does not exist — add a new file with `files` instead"
    if rel not in read_paths:
        return f"Read {rel} with read_project_file before editing it"
    return None


def _plan_new_files(
    root: Path,
    mode: ScaffoldMode,
    plan: ScaffoldPlan,
    allowed_dirs: tuple[str, ...],
    *,
    allow_python: bool,
    problems: list[str],
) -> tuple[list[PlannedChange], set[Path]]:
    root_res = root.resolve()
    changes: list[PlannedChange] = []
    targets: set[Path] = set()
    for f in plan.files:
        try:
            target = safe_relative_target(root, f.path, allowed_dirs)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        rel = target.relative_to(root_res).as_posix()
        if target in targets:
            problems.append(f"Duplicate file in plan: {rel}")
            continue
        targets.add(target)
        problem = _new_file_problem(target, rel, mode, allow_python=allow_python)
        if problem:
            problems.append(problem)
        else:
            changes.append(PlannedChange(target=target, original=None, new=f.content))
    return changes, targets


def _edited_text(raw: bytes, edits: list[FileEdit], rel: str) -> str:
    """The file's text after *edits*, with its own line endings kept.

    The model reads text with line endings normalized to ``\\n``, so a CRLF file is edited in that form and
    converted back. A file that mixes both is left as it is, and multi-line edits to it may not match.
    """
    text = raw.decode("utf-8")
    crlf = "\r\n" in text and text.count("\n") == text.count("\r\n")
    edited = apply_edits(text.replace("\r\n", "\n") if crlf else text, edits, path=rel)
    return edited.replace("\n", "\r\n") if crlf else edited


def _plan_edits(
    root: Path,
    plan: ScaffoldPlan,
    allowed_dirs: tuple[str, ...],
    read_paths: set[str],
    *,
    allow_python: bool,
    new_targets: set[Path],
    problems: list[str],
) -> list[PlannedChange]:
    """Apply each file's edits, in order, to what the project holds now."""
    root_res = root.resolve()
    grouped: dict[Path, tuple[str, list[FileEdit]]] = {}
    for edit in plan.edits:
        try:
            target = safe_relative_target(root, edit.path, allowed_dirs)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        grouped.setdefault(target, (target.relative_to(root_res).as_posix(), []))[1].append(edit)
    changes: list[PlannedChange] = []
    for target, (rel, edits) in grouped.items():
        if target in new_targets:
            problems.append(f"{rel} is both created in `files` and edited in `edits`")
            continue
        problem = _edit_problem(target, rel, read_paths, allow_python=allow_python)
        if problem:
            problems.append(problem)
            continue
        raw = target.read_bytes()
        try:
            new_text = _edited_text(raw, edits, rel)
        except UnicodeDecodeError:
            problems.append(f"{rel} is not UTF-8 text, so it cannot be edited")
            continue
        except EditError as exc:
            problems.append(str(exc))
            continue
        changes.append(PlannedChange(target=target, original=raw, new=new_text))
    return changes


def plan_changes(
    root: Path,
    mode: ScaffoldMode,
    plan: ScaffoldPlan,
    allowed_dirs: tuple[str, ...],
    read_paths: set[str],
    *,
    allow_python: bool,
) -> list[PlannedChange]:
    """Every file the plan changes, or :class:`ScaffoldError` listing *every* problem in it.

    Collects all problems, not just the first, so one retry has everything it needs to fix.
    """
    if not plan.files and not plan.edits:
        if plan.summary.strip():
            raise NothingToDo(
                f"abt {mode.name} made no changes. The model said: {plan.summary.strip()}",
                code=mode.code("NOTHING_TO_DO"),
            )
        raise ScaffoldError(mode.empty_plan_error, code=mode.code("INVALID_PLAN"))
    problems: list[str] = []
    changes, new_targets = _plan_new_files(root, mode, plan, allowed_dirs, allow_python=allow_python, problems=problems)
    if plan.edits and not mode.allows_edits:
        problems.append("abt create only adds new files, so `edits` is not allowed. Return new paths in `files`.")
    elif plan.edits:
        changes += _plan_edits(
            root,
            plan,
            allowed_dirs,
            read_paths,
            allow_python=allow_python,
            new_targets=new_targets,
            problems=problems,
        )
    if problems:
        raise ScaffoldError("\n".join(f"- {p}" for p in problems), code=mode.code("INVALID_PLAN"))
    if not any(c.changed for c in changes):
        raise ScaffoldError(
            "the plan changes nothing in the project. Make the change the request asks for.",
            code=mode.code("INVALID_PLAN"),
        )
    return changes


def _diff_lines(rel: str, change: PlannedChange) -> list[str]:
    old = change.original.decode("utf-8", errors="replace") if change.original is not None else ""
    return list(
        difflib.unified_diff(
            old.splitlines(), change.new.splitlines(), fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm=""
        )
    )


def format_change_summary(changes: Sequence[PlannedChange], root: Path) -> str:
    """What the user approves: a count line, then every changed file in full.

    Nothing is clipped. A reviewer who can't see the whole change can't approve it, and the CLI pages the
    summary when it is long.
    """
    root_res = root.resolve()
    shown = [c for c in changes if c.changed]
    if not shown:
        return "(no textual changes)"
    blocks: list[str] = []
    added = removed = created = 0
    for change in shown:
        rel = change.target.relative_to(root_res).as_posix()
        if change.original is None:
            created += 1
            body = change.new.splitlines()
            added += len(body)
            blocks.append("\n".join([f"+ {rel} (new)", *(f"    {line}" for line in body)]))
        else:
            diff = _diff_lines(rel, change)
            added += sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
            removed += sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
            blocks.append("\n".join([f"~ {rel}", *diff]))
    noun = "file" if len(shown) == 1 else "files"
    header = (
        f"{len(shown)} {noun} will change ({created} new, {len(shown) - created} edited, +{added} -{removed} lines)"
    )
    return "\n\n".join([header, *blocks])
