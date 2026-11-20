"""Filesystem path helpers shared by the agent runtime and doc generator."""

from __future__ import annotations

import os
from pathlib import Path


def logical_normpath(p: Path) -> Path:
    """Normalize ``..``/``.`` segments lexically, without resolving symlinks.

    Unlike ``Path.resolve()``, this never follows a symlinked ancestor (e.g. a
    git-sync-managed ``/workspace/repo``) onto whatever worktree happens to be live right
    now — which can be rotated/pruned by the time a *later* call runs in the same
    long-running dispatch. ``os.path.normpath`` still collapses ``..``/``.`` purely as
    string manipulation, so ``relative_to``-based containment checks downstream still reject
    path traversal.
    """
    return Path(os.path.normpath(str(p)))


def resolve_package_root(package_root: str | None, agent_dir: Path) -> Path:
    """Pick the directory that contains ``.agents/`` and/or ``external/`` for skill paths.

    Resolution order (mirrors a deployed bundle vs local monorepo checkout):

    1. Non-empty ``package_root`` (``PACKAGE_ROOT`` env / :class:`Settings.package_root`).
    2. ``agent_dir`` is an abt project (``abt.yaml``) or has ``.agents/``/``external/`` → treat it as
       root, so ``paths.skills`` roots resolve inside the project without a ``.agents/`` dir.
    3. Otherwise ``agent_dir.parent.parent`` (repo root when running from a nested path like ``agents/my_agent``).
    """
    # ``.absolute()`` (not ``.resolve()``): ``agent_dir`` may be a git-sync-managed symlink
    # (e.g. ``/workspace/repo``) whose target gets rotated/pruned mid-dispatch; resolving it
    # here would freeze the path onto one specific worktree that can vanish later.
    if package_root:
        return Path(package_root).absolute()
    if any((agent_dir / marker).exists() for marker in ("abt.yaml", ".agents", "external")):
        return agent_dir.absolute()
    return agent_dir.parent.parent.absolute()
