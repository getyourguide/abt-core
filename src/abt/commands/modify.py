"""``abt modify``: change existing project files from a prompt.

Runs :func:`~abt.commands.scaffold.scaffold_from_prompt` in :data:`~abt.commands.scaffold.MODIFY`
mode. Existing files change only through exact-match edits, and each edit must match a file the model read.
The plan is built and compiled in a copy of the project, and the project is touched only after approval.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.commands.scaffold import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_TIMEOUT_SECONDS,
    MODIFY,
    RESOURCE_DIRS,
    ScaffoldResult,
    scaffold_from_prompt,
)

if TYPE_CHECKING:
    from abt.profiles.models import ProfileTarget


async def modify_from_prompt(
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
    allow_python: bool = False,
) -> ScaffoldResult:
    """Change project files from *prompt* (see :func:`~abt.commands.scaffold.scaffold_from_prompt`)."""
    return await scaffold_from_prompt(
        MODIFY,
        project_root,
        prompt,
        allowed_dirs=RESOURCE_DIRS,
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


__all__ = ["modify_from_prompt"]
