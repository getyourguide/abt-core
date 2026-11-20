"""Declare ``/workspace/repos/`` mount for cloned git repositories."""

from __future__ import annotations

from pathlib import Path

from abt.infra.io.workspace import get_repos_root
from abt.packages.workspace_routes import WorkspaceRoute

# Bracket classes cover `.GIT` / `.LOCK-x` on case-insensitive filesystems.
_GIT_DIR = ".[gG][iI][tT]"
_LOCK_PREFIX = ".[lL][oO][cC][kK]-"
# The globstar the permission check uses does not cross dot-directories, so `**/.git` misses `.hid/.git`: each
# level of hidden directories above a `.git` needs a pattern of its own. This layer is a bounded convenience;
# what makes a nested repo harmless at any depth is that every git call carries command-line config overrides
# (see abt.integrations._subprocess_env._GIT_CONFIG_OVERRIDES).
_HIDDEN_DIR_LEVELS = 8


def _git_dir_globs() -> tuple[str, ...]:
    globs: list[str] = []
    for levels in range(_HIDDEN_DIR_LEVELS + 1):
        prefix = "**/" + ".*/**/" * levels
        globs += [f"{prefix}{_GIT_DIR}", f"{prefix}{_GIT_DIR}/**"]
    return tuple(globs)


def get_routes(_workspace_dir: Path) -> list[WorkspaceRoute]:
    """Mount at the exact directory the ``git_*`` tools already agree on.

    Must resolve to :func:`get_repos_root`, not a ``workspace_dir``-derived path — that
    choke point is workflow/run-scoped (``workflow_run_id_var``/``agent_run_dir_var``), and
    a static ``workspace_dir / "target" / "repos"`` would silently diverge from it again.
    ``_workspace_dir`` is unused: every ``get_routes(workspace_dir)`` module must accept it
    (see :func:`abt.packages.workspace_routes.collect_workspace_routes`), but this route's
    disk path never derives from it.
    """
    promoting = frozenset({"git_clone"})
    # git reads `.git` (a file in a worktree) on every call and runs the programs its config names (core.fsmonitor),
    # so a write there is code execution. The `.lock-*` entries are the repo locks the git tools wait on: a model
    # that plants one, with a live PID inside, would stall every locked tool.
    protected = (*_git_dir_globs(), f"{_LOCK_PREFIX}*", f"{_LOCK_PREFIX}*/**")
    return [
        WorkspaceRoute(
            virtual_prefix="/workspace/repos/",
            disk_path=get_repos_root(),
            read_only=False,
            promoting_tools=promoting,
            write_protected=protected,
        ),
    ]
