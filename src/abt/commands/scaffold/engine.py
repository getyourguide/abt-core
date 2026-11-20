"""The LLM-scaffolding engine behind ``abt create`` and ``abt modify``.

One generate → write → compile → repair loop (:func:`scaffold_from_prompt`), grounded in the
project-layout spec and a bounded read-only tool loop. The two commands differ only in their
:class:`ScaffoldMode`: ``create`` never overwrites, ``modify`` may (after the model read the
file in full). Every write is snapshotted and restored unless the attempt compiles and the
caller accepts it, so a failed or declined call leaves the project exactly as it was.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from abt.commands.scaffold.model import ModelClock, ModelUsage, agenerate_plan
from abt.commands.scaffold.plan import (
    NothingToDo,
    ScaffoldError,
    ScaffoldPlan,
    format_change_summary,
    plan_changes,
)
from abt.commands.scaffold.spec import (
    PROVIDERS_DIR,
    RESOURCE_DIRS,
    USER_TEMPLATE,
    ScaffoldMode,
    build_system_prompt,
    format_qa_block,
)
from abt.commands.scaffold.stage import (
    PlannedChange,
    StageError,
    apply_changes,
    preserved_environ,
    restore_originals,
    revert_staged,
    stage_changes,
    staging_copy,
)
from abt.commands.scaffold.tools import list_existing_resources, make_scaffold_tools
from abt.contracts.events import CompileStep, EventBus, emit, event_bus_scope_cm
from abt.exceptions import AbtError
from abt.infra.llm.llm_helpers import truncate_text
from abt.llm_providers import create_model
from abt.log import get_logger
from abt.project_root import resolve_project_root
from abt.runtime_context import activate_project, get_profile

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import BaseMessage

    from abt.artifacts import WritableManifest
    from abt.profiles.models import ProfileTarget
    from abt.sources import SourceResource

logger = get_logger(__name__)


def find_unresolved_source_type(manifest: WritableManifest, *, project_root: Path) -> SourceResource | None:
    """First declared source (if any) whose ``type:`` has no registered provider.

    ``abt compile`` doesn't resolve source types against the provider registry (many
    projects compile before installing every optional extra), so this closes the gap for
    ``create``/``modify``'s own "validated via compile" claim specifically.
    """
    from abt.project import ProjectContext
    from abt.sources.registry import resolve_source_provider

    providers_dir = ProjectContext.from_root(project_root).providers_dir
    for src in manifest.sources.values():
        if resolve_source_provider(src.type, providers_dir=providers_dir, project_root=project_root) is None:
            return src
    return None


def unresolved_source_type_error(manifest: WritableManifest, *, project_root: Path) -> str | None:
    """Ready-to-feed-back retry-loop error when a declared source's ``type:`` doesn't
    resolve, else ``None`` — shared by ``create``'s and ``modify``'s post-compile gate."""
    src = find_unresolved_source_type(manifest, project_root=project_root)
    if src is None:
        return None
    return (
        f"Source '{src.name}' declares type: {src.type!r}, which has no registered source provider "
        "(compile doesn't catch this — it only resolves at first fetch). Use one of the built-in "
        "source types or omit the source node entirely instead of inventing a fetch type."
    )


#: Hard ceiling on clarifying-question rounds across a whole create/modify call. A
#: question round doesn't consume ``max_attempts`` (see ``resolve_clarifying_question``
#: callers), so this exists purely to stop a model that ignores the "guess instead"
#: guidance from looping forever.
MAX_CLARIFYING_ROUNDS = 5


def emit_attempt_failed(attempt: int, max_attempts: int, reason: str) -> None:
    """Explicit retry-boundary progress line for create/modify's attempt loop.

    Without this, the compile-validation sub-call's own generic "Manifest ready"
    progress line can read as success right before the next attempt's "Generating
    files… (attempt N+1)" line appears — looking like a new attempt started while the
    previous one was still running, when it had in fact already failed.
    """
    next_step = "retrying…" if attempt < max_attempts else "giving up."
    emit(CompileStep(message=f"Attempt {attempt}/{max_attempts} failed — {next_step} ({truncate_text(reason, 160)})"))


#: Answer recorded when nobody can be asked (``--no-questions``, or an SDK call without ``ask``).
NO_ONE_TO_ASK = "(no one is available to answer right now — make your best reasonable assumption and return the plan)"


def resolve_clarifying_question(question: str, ask: Callable[[str], str] | None, *, log_label: str) -> tuple[str, str]:
    """Turn a model's ``clarifying_question`` into a (question, answer) pair for the next prompt.

    Without *ask* the model gets :data:`NO_ONE_TO_ASK` and keeps working on the same attempt, so an
    unanswerable question never costs one of the ``max_attempts``.
    """
    if ask is None:
        logger.info("[%s] asked a question with no ask() available", log_label)
        return question, NO_ONE_TO_ASK
    # *ask* itself is what shows *question* to the human (the CLI's interactive prompt
    # echoes it as the prompt text) — this progress line stays generic so the question
    # isn't printed twice in a row.
    emit(CompileStep(message="Model asked a clarifying question — waiting for an answer…"))
    answer = ask(question).strip() or "(no additional detail given — use your judgment)"
    logger.info("[%s] asked a question, got an answer", log_label)
    return question, answer


DEFAULT_MAX_ATTEMPTS = 3

#: Model seconds per attempt, shared by every model call in that attempt (exploration rounds and the
#: final plan). Time a person spends answering a clarifying question doesn't count.
DEFAULT_TIMEOUT_SECONDS = 180.0


@dataclass(slots=True)
class ScaffoldResult:
    """Outcome of :func:`scaffold_from_prompt`.

    *applied* is ``False`` when the caller declined the confirmation — the project was never touched,
    every list is empty and *manifest* is ``None``. *written* lists only files whose content changed.
    """

    applied: bool
    summary: str
    manifest: WritableManifest | None
    written: list[Path] = field(default_factory=list)
    created: list[Path] = field(default_factory=list)
    overwritten: list[Path] = field(default_factory=list)
    attempts: int = 0
    usage: ModelUsage = field(default_factory=ModelUsage)


@dataclass
class _Clarifications:
    """The model's clarifying questions and the answers it got, shared by every attempt of one call."""

    answered: list[tuple[str, str]] = field(default_factory=list)
    asked: int = 0


async def _next_plan(
    model: BaseChatModel,
    mode: ScaffoldMode,
    messages: Callable[[], list[BaseMessage]],
    tools: list[BaseTool],
    *,
    ask: Callable[[str], str] | None,
    clarifications: _Clarifications,
    clock: ModelClock,
    usage: ModelUsage,
) -> tuple[ScaffoldPlan | None, str | None]:
    """One model answer that is a plan, or ``(None, error)`` to spend the attempt on.

    A clarifying question is answered and the model asked again without spending an attempt;
    :data:`MAX_CLARIFYING_ROUNDS` caps them across the whole call.
    """
    while True:
        try:
            candidate = await agenerate_plan(
                model, messages(), ScaffoldPlan, tools, timeout_seconds=clock.seconds, clock=clock, usage=usage
            )
        except Exception as exc:
            return None, str(exc) or type(exc).__name__
        if not candidate.clarifying_question or candidate.files or candidate.edits:
            return candidate, None
        clarifications.asked += 1
        if clarifications.asked > MAX_CLARIFYING_ROUNDS:
            raise ScaffoldError(
                f"Model asked {clarifications.asked} clarifying questions without producing a plan. "
                f"The last one was: {candidate.clarifying_question.strip()!r}. "
                "Put that detail in the prompt and run the command again.",
                code=mode.code("TOO_MANY_QUESTIONS"),
            )
        clarifications.answered.append(
            resolve_clarifying_question(candidate.clarifying_question, ask, log_label=mode.label)
        )


def _check_usage(
    mode: ScaffoldMode, task: str, max_attempts: int, timeout_seconds: float, *, has_confirm: bool
) -> None:
    """Refuse a call that can never succeed, before any model call is paid for."""
    checks = (
        (not task, "prompt must not be empty"),
        (max_attempts < 1, "max_attempts must be >= 1"),
        (timeout_seconds <= 0, "timeout_seconds must be > 0"),
        (not has_confirm, f"{mode.name} requires auto_approve=True or a confirm callback"),
    )
    problem = next((message for violated, message in checks if violated), None)
    if problem:
        raise ScaffoldError(problem, code=mode.code("USAGE"))


def _compile_check(
    root: Path,
    *,
    target: str | None,
    profiles_dir: str | Path | None,
    profile: dict[str, Any] | ProfileTarget | None,
    publish_profile_env: bool,
) -> tuple[WritableManifest | None, str | None]:
    """``(manifest, None)`` when *root* compiles in the mode the project asks for, else ``(None, why)``."""
    from abt.commands.compile import compile_project
    from abt.commands.flags import effective_live_compile

    try:
        manifest = compile_project(
            root,
            target=target,
            profiles_dir=profiles_dir,
            profile=profile,
            write_manifest_file=False,
            write_compiled=False,
            live=effective_live_compile(),
            publish_profile_env=publish_profile_env,
        )
    except Exception as exc:
        return None, str(exc)
    source_type_error = unresolved_source_type_error(manifest, project_root=root)
    return (None, source_type_error) if source_type_error else (manifest, None)


def _require_default_layout(root: Path, mode: ScaffoldMode, allowed_dirs: tuple[str, ...]) -> None:
    """Fail before any model call when ``paths:`` in abt.yaml moves a folder this command writes to.

    The plan names the default folders. Files written there would be invisible to the compiler, and every
    attempt would end in a confusing compile error.
    """
    from abt.project.context import ProjectContext

    ctx = ProjectContext.from_root(root)
    moved = []
    for name in allowed_dirs:
        configured = getattr(ctx, f"{name}_dir", None)
        if configured is not None and configured.resolve() != (root / name).resolve():
            moved.append(f"{name}/ -> {os.path.relpath(configured, root)}")
    if moved:
        raise ScaffoldError(
            f"abt {mode.name} writes to the default folder names, but `paths:` in abt.yaml moves "
            f"{', '.join(moved)}. Reset those paths, or make the change by hand.",
            code=mode.code("USAGE"),
        )


def _project_model(
    mode: ScaffoldMode,
    root: Path,
    *,
    target: str | None,
    profiles_dir: str | Path | None,
    profile: dict[str, Any] | ProfileTarget | None,
    publish_profile_env: bool,
) -> BaseChatModel:
    """The project's chat model. Strict ``activate_project`` (not the safe variant): this always
    needs a real model, so a missing/invalid ``profiles.yaml`` must surface its specific cause."""
    pd = Path(profiles_dir).resolve() if profiles_dir else None
    try:
        activate_project(root, profiles_dir=pd, target=target, publish_profile_env=publish_profile_env, profile=profile)
        model: BaseChatModel = create_model(get_profile())
        return model
    except (AbtError, ValueError, FileNotFoundError) as exc:
        raise ScaffoldError(f"No usable model profile for this project: {exc}", code=mode.code("NO_PROFILE")) from exc


def _commit(
    root: Path,
    mode: ScaffoldMode,
    changes: Sequence[PlannedChange],
    plan: ScaffoldPlan,
    *,
    attempt: int,
    usage: ModelUsage,
    target: str | None,
    profiles_dir: str | Path | None,
    profile: dict[str, Any] | ProfileTarget | None,
    publish_profile_env: bool,
) -> ScaffoldResult:
    """Write an approved plan into the real project, then compile the real project for the manifest.

    The staged compile already passed, so the second compile only guards against the copy missing something
    the real project has. If it fails, the plan is rolled back.
    """
    applied = [c for c in changes if c.changed]
    try:
        created_dirs = apply_changes(applied)
    except StageError as exc:
        # A file that moved during review is a different problem from a disk that refused the write.
        raise ScaffoldError(str(exc), code=mode.code("STALE" if exc.code == "E_SCAFFOLD_STALE" else "IO")) from exc
    # The copy already showed its progress; a second "Manifest ready" would only make the user wonder what ran twice.
    with event_bus_scope_cm(EventBus()):
        manifest, error = _compile_check(
            root, target=target, profiles_dir=profiles_dir, profile=profile, publish_profile_env=publish_profile_env
        )
    if manifest is None:
        restore_originals(applied, created_dirs)
        raise ScaffoldError(
            f"the plan compiled in a copy of the project but not in the project itself, so it was rolled back: {error}",
            code=mode.code("FAILED"),
        )
    return ScaffoldResult(
        applied=True,
        summary=plan.summary,
        manifest=manifest,
        written=[c.target for c in applied],
        created=[c.target for c in applied if c.original is None],
        overwritten=[c.target for c in applied if c.original is not None],
        attempts=attempt,
        usage=usage,
    )


def _progress_message(doing: str, attempt: int, max_attempts: int) -> str:
    """The first try just says what is happening; only a retry mentions attempts."""
    return f"{doing}…" if attempt == 1 else f"{doing} again (attempt {attempt} of {max_attempts})…"


def _review_and_commit(
    root: Path,
    mode: ScaffoldMode,
    changes: Sequence[PlannedChange],
    plan: ScaffoldPlan,
    *,
    attempt: int,
    usage: ModelUsage,
    auto_approve: bool,
    confirm: Callable[[str], bool] | None,
    compile_args: dict[str, Any],
) -> ScaffoldResult:
    """Show the full change unless auto-approved, then apply it. A declined plan leaves the project alone."""
    if not auto_approve:
        assert confirm is not None  # validated up front
        if not confirm(format_change_summary(changes, root)):
            return ScaffoldResult(applied=False, summary=plan.summary, manifest=None, attempts=attempt, usage=usage)
    return _commit(root, mode, changes, plan, attempt=attempt, usage=usage, **compile_args)


async def scaffold_from_prompt(
    mode: ScaffoldMode,
    project_root: str | Path,
    prompt: str,
    *,
    allowed_dirs: tuple[str, ...],
    confirm: Callable[[str], bool] | None = None,
    auto_approve: bool = False,
    ask: Callable[[str], str] | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    publish_profile_env: bool = True,
    allow_python: bool = False,
) -> ScaffoldResult:
    """Generate or change project files from *prompt*, validated by compiling a copy of the project.

    Each attempt: ask the model for a plan, write it into a copy, compile the copy. A failure goes back to
    the model, up to *max_attempts* tries. An approved plan is then applied to the real project and compiled
    there. The real project is untouched until approval. *timeout_seconds* is model time per attempt.
    Requires ``auto_approve=True`` or a *confirm* callback (``str -> bool``, given
    :func:`format_change_summary`). If *ask* is given, the model's clarifying question is put to it and the
    answer folded into the next call; without it the model is told to proceed on its best assumption.
    """
    task = (prompt or "").strip()
    _check_usage(mode, task, max_attempts, timeout_seconds, has_confirm=auto_approve or confirm is not None)
    if allow_python:
        allowed_dirs = (*allowed_dirs, PROVIDERS_DIR)

    root = resolve_project_root(str(project_root))
    _require_default_layout(root, mode, allowed_dirs)
    model = _project_model(
        mode, root, target=target, profiles_dir=profiles_dir, profile=profile, publish_profile_env=publish_profile_env
    )
    compile_args: dict[str, Any] = {
        "target": target,
        "profiles_dir": profiles_dir,
        "profile": profile,
        "publish_profile_env": publish_profile_env,
    }

    existing = list_existing_resources(root, (*RESOURCE_DIRS, PROVIDERS_DIR))
    tools, read_paths = make_scaffold_tools(root, allowed_dirs)
    system = build_system_prompt(root, mode, allowed_dirs, allow_python=allow_python)
    usage = ModelUsage()
    previous_error: str | None = None
    clarifications = _Clarifications()

    def messages() -> list[BaseMessage]:
        repair = f"\n## Previous attempt failed\n{previous_error}\n" if previous_error else ""
        user = USER_TEMPLATE.format(
            prompt=task,
            heading=mode.existing_heading,
            existing=existing,
            qa=format_qa_block(clarifications.answered),
            repair=repair,
        )
        return [SystemMessage(content=system), HumanMessage(content=user)]

    def failed(attempt: int, reason: str) -> None:
        nonlocal previous_error
        previous_error = reason
        logger.warning("[%s] attempt=%d failed: %s", mode.label, attempt, reason)
        emit_attempt_failed(attempt, max_attempts, reason)

    with staging_copy(root) as stage:
        backup: dict[Path, bytes | None] = {}
        for attempt in range(1, max_attempts + 1):
            revert_staged(stage, backup)
            backup = {}
            logger.info("[%s] attempt=%d/%d prompt_chars=%d", mode.label, attempt, max_attempts, len(task))
            emit(CompileStep(message=_progress_message(mode.generating, attempt, max_attempts)))
            clock = ModelClock(timeout_seconds)
            plan, error = await _next_plan(
                model,
                mode,
                messages,
                tools,
                ask=ask,
                clarifications=clarifications,
                clock=clock,
                usage=usage,
            )
            if plan is None:
                failed(attempt, error or "no plan")
                continue
            try:
                changes = plan_changes(root, mode, plan, allowed_dirs, read_paths, allow_python=allow_python)
                backup = stage_changes(root, stage, changes)
            except NothingToDo:
                raise
            except (ScaffoldError, StageError) as exc:
                failed(attempt, str(exc))
                continue

            emit(CompileStep(message=f"{mode.validating}…"))
            with preserved_environ():
                manifest, error = _compile_check(stage, **compile_args)
            if manifest is None:
                failed(attempt, error or "compile failed")
                continue

            return _review_and_commit(
                root,
                mode,
                changes,
                plan,
                attempt=attempt,
                usage=usage,
                auto_approve=auto_approve,
                confirm=confirm,
                compile_args=compile_args,
            )

        raise ScaffoldError(
            f"abt {mode.name} failed after {max_attempts} attempt(s): {previous_error}", code=mode.code("FAILED")
        )
