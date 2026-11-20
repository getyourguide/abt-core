"""Shared helpers for the git tools: input checks and the shallow-clone retry."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from abt.packages.tool_exec import deepen_clone, is_shallow, repos_root, resolve_repo_dir


def out_of_range(name: str, value: int, low: int, high: int) -> str | None:
    """Reject instead of clamping: a silently reduced value returns a plausible but wrong answer."""
    if low <= value <= high:
        return None
    return f"[ERROR] {name} must be between {low} and {high}, got {value}."


_FAILURE_PREFIXES = ("[ERROR]", "[INVALID", "[TIMEOUT]")


def failed(text: str) -> bool:
    """Whether a tool result is an error: ``[ERROR]``, ``[INVALID COMMAND]``, ``[INVALID]`` or ``[TIMEOUT]``."""
    return text.startswith(_FAILURE_PREFIXES)


_MISSING_REVISION = re.compile(
    r"unknown revision|bad revision|bad object|ambiguous argument|not a valid object name|invalid revision range",
    re.IGNORECASE,
)
_DEEPEN_STEP = 50


def with_deepen(repo_name: str, call: Callable[[], str]) -> str:
    """Run *call*; if it failed because a revision is missing from a shallow clone, fetch more history and retry once.

    A shallow clone (the default) holds only the tip, so ``HEAD~1`` or an older SHA does not exist yet. Failing with
    git's raw message makes the model guess; fetching what it asked for is what it would do next anyway.
    """
    out = call()
    if not (failed(out) and _MISSING_REVISION.search(out)):
        return out
    repo_dir = resolve_repo_dir(repos_root(), repo_name.strip())
    if not (isinstance(repo_dir, Path) and is_shallow(repo_dir)):
        return out
    if failed(deepen_clone(repo_name, _DEEPEN_STEP)):
        return out
    retried = call()
    if failed(retried) and _MISSING_REVISION.search(retried):
        return (
            f"{retried}\nHint: this clone is shallow and still lacks that revision. git_deepen(extra_commits=...) "
            "fetches more history, or git_clone it again with depth=0 or since=..."
        )
    return retried
