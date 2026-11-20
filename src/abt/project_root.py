"""Resolve ABT project root from a path string (CLI, SDK, bootstrap)."""

from __future__ import annotations

from pathlib import Path

from abt.exceptions import AbtError


def _normalized(project_root: str) -> str:
    return (project_root or ".").strip() or "."


def _walks_parents(project_root: str) -> bool:
    # ``./`` names the same directory as ``.``, so it walks upward too.
    return Path(_normalized(project_root)) == Path(".")


def resolve_project_root(project_root: str) -> Path:
    """Return absolute project root.

    When *project_root* is the default ``.`` (or ``./``), walk from the resolved start
    directory upward for the nearest ``abt.yaml``. That keeps ``target/`` and
    runtime context files under the real project when the invoker runs from a
    subdirectory (e.g. ``agents/``).

    For any other *project_root* value, resolve relative to :func:`Path.cwd`
    (if relative) and return without walking parents.
    """
    raw = _normalized(project_root)
    start = Path(raw).expanduser()
    # ``.absolute()`` (not ``.resolve()``) keeps a symlinked root logical so long-running
    # services survive git-sync symlink rotation — see abt.runtime_context.activate_project.
    if not start.is_absolute():
        start = (Path.cwd() / start).absolute()
    else:
        start = start.absolute()

    if not _walks_parents(raw):
        return start

    for candidate in [start, *start.parents]:
        if (candidate / "abt.yaml").is_file():
            return candidate
    return start


def require_project_root(project_root: str) -> Path:
    """Return the project root, raising when it holds no ``abt.yaml``.

    Without this, a command run in the wrong directory compiles an empty project and writes
    ``target/`` there, which hides the mistake.
    """
    root = resolve_project_root(project_root)
    if not (root / "abt.yaml").is_file():
        raise AbtError(
            f"No abt.yaml found in {root} or any parent directory."
            if _walks_parents(project_root)
            else f"No abt.yaml found in {root}.",
            code="E_NO_PROJECT",
            hint="Run from inside an abt project, pass --project-root, or create one with `abt init`.",
        )
    return root
