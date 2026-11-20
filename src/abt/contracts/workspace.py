"""Per-invocation workspace override (thread/async safe)."""

from __future__ import annotations

import contextvars
import os
from pathlib import Path

_agent_workspace_var: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "abt_agent_workspace",
    default=None,
)


def get_agent_workspace_override() -> Path | None:
    """Return the active workspace override, if any."""
    return _agent_workspace_var.get()


def set_agent_workspace_override(workspace: Path) -> contextvars.Token[Path | None]:
    """Bind *workspace* for the current context; return a reset token."""
    # Unlike the project-root-derived fallback in ``resolve_agent_workspace_dir`` below, every
    # current caller of this override passes a freshly created scratch directory (e.g.
    # ``stateless_scratch``'s ``tempfile.mkdtemp()``), never the git-sync-managed project root
    # symlink — so ``.resolve()`` here is not subject to the git-sync rotation hazard.
    return _agent_workspace_var.set(workspace.resolve())


def reset_agent_workspace_override(token: contextvars.Token[Path | None]) -> None:
    """Restore the previous workspace override."""
    _agent_workspace_var.reset(token)


def resolve_agent_workspace_dir(*, project_root: Path | str) -> Path:
    """Return workspace base: ContextVar override, then ``AGENT_WORKSPACE_DIR``, else *project_root*."""
    ws_override = get_agent_workspace_override()
    if ws_override is not None:
        return ws_override
    # ``.absolute()`` (not ``.resolve()``) throughout: *project_root* (and potentially
    # ``AGENT_WORKSPACE_DIR``) may be a git-sync-managed symlink that gets rotated/pruned
    # mid-dispatch; resolving it here would freeze every workspace-derived path (including
    # ``ABT_TARGET_DIR``, see ``ProjectContext.apply_env``) onto one specific worktree.
    env = os.environ.get("AGENT_WORKSPACE_DIR", "").strip()
    if env:
        return Path(env).expanduser().absolute()
    return Path(project_root).absolute()


def resolve_workspace_target_dir(*, project_root: Path | str) -> Path:
    """Return ``<workspace>/target`` for runtime artifact writes (hooks, side effects, …)."""
    return resolve_agent_workspace_dir(project_root=project_root) / "target"


__all__ = [
    "get_agent_workspace_override",
    "reset_agent_workspace_override",
    "resolve_agent_workspace_dir",
    "resolve_workspace_target_dir",
    "set_agent_workspace_override",
]
