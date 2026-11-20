"""Stateless run scratch workspace lifecycle."""

from __future__ import annotations

import contextvars
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from abt.exceptions import AbtError
from abt.project_root import resolve_project_root


def _resolve_user_path(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _assert_stateless_scratch_outside_project(*, project_root: Path, scratch: Path) -> None:
    """Reject scratch workspaces that would write under the project checkout."""
    root = project_root.resolve()
    resolved = scratch.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return
    raise AbtError(
        "Stateless mode requires a temp workspace outside the project root (would write under the checkout). "
        "Set TMPDIR to a directory outside the project or unset AGENT_WORKSPACE_DIR.",
        code="E_STATELESS_WORKSPACE",
    )


@contextmanager
def stateless_scratch(
    *,
    project_root: str | Path,
) -> Iterator[Path]:
    """Yield an auto-created temp workspace and remove it on exit.

    ``--stateless`` always uses ``tempfile.mkdtemp(prefix="abt-run-")``; any
    ``--workspace`` flag is ignored so runtime writes never land in a
    user-managed directory by accident.
    """
    root = resolve_project_root(str(project_root)).resolve()
    from abt.contracts.workspace import reset_agent_workspace_override, set_agent_workspace_override

    ws_token: contextvars.Token[Path | None] | None = None
    owned = Path(tempfile.mkdtemp(prefix="abt-run-"))
    scratch = owned
    prev_ws = os.environ.get("AGENT_WORKSPACE_DIR")
    prev_target = os.environ.get("ABT_TARGET_DIR")
    try:
        _assert_stateless_scratch_outside_project(project_root=root, scratch=scratch)
        ws_token = set_agent_workspace_override(scratch)
        yield scratch
    finally:
        if ws_token is not None:
            reset_agent_workspace_override(ws_token)
        if prev_ws is None:
            os.environ.pop("AGENT_WORKSPACE_DIR", None)
        else:
            os.environ["AGENT_WORKSPACE_DIR"] = prev_ws
        if prev_target is None:
            os.environ.pop("ABT_TARGET_DIR", None)
        else:
            os.environ["ABT_TARGET_DIR"] = prev_target
        if owned.exists():
            shutil.rmtree(owned, ignore_errors=True)


@contextmanager
def stateless_invocation(
    *,
    project_root: str,
    workspace: str | None,
    stateless: bool,
) -> Iterator[str | None]:
    """Resolve the effective workspace for one CLI/runner invocation.

    When *stateless* is true, always yields an auto-created temp directory and
    ignores *workspace* (including ``--workspace`` and ``AGENT_WORKSPACE_DIR``).
    """
    if not stateless:
        yield workspace
        return
    from abt.infra.cli_logging import ephemeral_logs_scope

    with ephemeral_logs_scope(), stateless_scratch(project_root=project_root) as scratch:
        yield str(scratch)


def _skip_offloaded_blobs(run_dir: Path) -> Callable[[str, list[str]], set[str]]:
    """Leave ``<run>/blobs/`` out of an export.

    ``flags.offload_binary_content`` writes there the images and PDFs the agent read, only so the
    checkpoint can reference them. Nothing reads them after the run, and they are user-supplied
    content that no export carried before, so copying them to an artifact store would publish it.
    """

    def ignore(directory: str, names: list[str]) -> set[str]:
        return {"blobs"} & set(names) if Path(directory) == run_dir else set()

    return ignore


def export_run_artifacts(
    *,
    run_results_dir: Path,
    artifact_dir: Path,
    run_id: str | None = None,
) -> Path | None:
    """Copy ``run_results/<run_id>/`` into *artifact_dir*; return destination path."""
    if not run_results_dir.is_dir():
        return None
    resolved_run_id = resolve_artifact_run_id(run_results_dir, run_id=run_id)
    if resolved_run_id is None:
        return None
    src = run_results_dir / resolved_run_id
    if not src.is_dir():
        return None
    artifact_dir = _resolve_user_path(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    dest = artifact_dir / src.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=_skip_offloaded_blobs(src))
    return dest


def resolve_artifact_run_id(run_results_dir: Path, *, run_id: str | None = None) -> str | None:
    """Return the run-results subdirectory name to export."""
    if run_id and run_id.strip():
        return run_id.strip()
    if not run_results_dir.is_dir():
        return None
    candidates: list[Path] = []
    for entry in run_results_dir.iterdir():
        if not entry.is_dir() or entry.name.startswith("_"):
            continue
        if (entry / "run_results.json").is_file():
            candidates.append(entry)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime).name


__all__ = [
    "export_run_artifacts",
    "resolve_artifact_run_id",
    "stateless_invocation",
    "stateless_scratch",
]
