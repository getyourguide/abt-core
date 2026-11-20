"""``abt create``: generate new project files (agents, workflows, sources, tests, ...) from a prompt.

Runs :func:`~abt.commands.scaffold.scaffold_from_prompt` in :data:`~abt.commands.scaffold.CREATE`
mode: a plan only adds new files. The plan is built and compiled in a copy of the project, and the project is
touched only after approval.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.commands.scaffold import (
    CREATE,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_TIMEOUT_SECONDS,
    RESOURCE_DIRS,
    ScaffoldError,
    ScaffoldResult,
    scaffold_from_prompt,
)

if TYPE_CHECKING:
    from abt.profiles.models import ProfileTarget

#: Directories a caller may opt out of via ``skip_dirs`` — every one except ``agents``,
#: since a plan with no agent at all defeats the point of ``abt create``.
SKIPPABLE_DIRS = frozenset(RESOURCE_DIRS) - {"agents"}


async def create_from_prompt(
    project_root: str | Path,
    prompt: str,
    *,
    confirm: Callable[[str], bool] | None = None,
    auto_approve: bool = False,
    ask: Callable[[str], str] | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    publish_profile_env: bool = True,
    skip_dirs: frozenset[str] = frozenset(),
    allow_python: bool = False,
) -> ScaffoldResult:
    """Generate project files from *prompt* (see :func:`~abt.commands.scaffold.scaffold_from_prompt`).

    *skip_dirs* excludes resource kinds from the plan (e.g. ``{"tests"}``); see :data:`SKIPPABLE_DIRS`.
    *allow_python* lets the plan write ``*.py`` files, which run during validation. Off by default.
    """
    if not skip_dirs <= SKIPPABLE_DIRS:
        raise ScaffoldError(
            f"skip_dirs {sorted(skip_dirs - SKIPPABLE_DIRS)} invalid; choose from {sorted(SKIPPABLE_DIRS)}",
            code=CREATE.code("USAGE"),
        )
    return await scaffold_from_prompt(
        CREATE,
        project_root,
        prompt,
        allowed_dirs=tuple(d for d in RESOURCE_DIRS if d not in skip_dirs),
        confirm=confirm,
        auto_approve=auto_approve,
        ask=ask,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        max_attempts=max_attempts,
        timeout_seconds=timeout_seconds,
        publish_profile_env=publish_profile_env,
        allow_python=allow_python,
    )


__all__ = ["SKIPPABLE_DIRS", "create_from_prompt"]
