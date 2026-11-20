"""Reset ``workspace/target`` (``abt clean``)."""

from __future__ import annotations

import shutil
from pathlib import Path

from abt.infra.io.private_files import ensure_private_dir
from abt.infra.io.workspace import INFLIGHT_MARKER_DIRNAME, inflight_run_names, target_lock
from abt.log import get_logger

logger = get_logger(__name__)


def _safe_artifacts_target(workspace: Path) -> Path | None:
    """Return the ``target`` directory to wipe, or ``None`` if unsafe (symlink escape)."""
    ws = workspace.resolve()
    target = ws / "target"
    if target.is_symlink():
        logger.warning("Removing symlink at %s (not following outside workspace)", target)
        target.unlink()
        target.mkdir(parents=True, exist_ok=True)
        return None
    try:
        resolved = target.resolve()
        resolved.relative_to(ws)
    except (OSError, ValueError) as exc:
        logger.warning("Refusing to reset artifacts outside workspace %s: %s", ws, exc)
        return None
    if resolved.is_symlink():
        logger.warning("Refusing to reset symlink target %s", resolved)
        return None
    return resolved


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass  # an overlapping run (an embedder's concurrent ainvoke) is removing it too; the mkdir below still holds


def _wipe_candidates(art: Path, inflight: frozenset[str]) -> list[Path]:
    """What wiping *art* removes: all of it but ``run_results/<name>`` and its ``.inflight/<name>`` marker for
    each *inflight* name. One enumerator for the wipe and its ``--dry-run`` preview, so they cannot disagree."""
    doomed = [child for child in sorted(art.iterdir()) if child.name not in ("run_results", INFLIGHT_MARKER_DIRNAME)]
    for group in (art / "run_results", art / INFLIGHT_MARKER_DIRNAME):
        if group.is_symlink():
            doomed.append(group)  # unlink it: walking through would delete the unmarked entries of its target
        elif group.is_dir():
            doomed.extend(entry for entry in sorted(group.iterdir()) if entry.name not in inflight)
    return doomed


def _remove_except_inflight_runs(art: Path, inflight: frozenset[str]) -> None:
    """Wipe *art* but keep ``run_results/<name>`` and its ``.inflight/<name>`` marker for each *inflight* name."""
    for path in _wipe_candidates(art, inflight):
        _remove(path)


def _wipe_target(art: Path) -> None:
    if art.is_dir():
        inflight = inflight_run_names(art)
        if inflight:
            try:
                _remove_except_inflight_runs(art, inflight)
            except FileNotFoundError:
                pass  # another reset listed an entry this one then lost; nothing left to wipe there
            logger.info("Reset %s, kept in-flight runs: %s", art, ", ".join(sorted(inflight)))
        else:
            _remove(art)
            logger.info("Removed %s (artifacts reset)", art)
    elif art.exists():
        logger.warning("Removing non-directory at %s (artifacts reset)", art)
        art.unlink()
    ensure_private_dir(art)


def reset_artifacts_dir(workspace: Path) -> None:
    """Delete ``workspace/target`` (if present) and recreate an empty directory.

    ``run_results/<run_id>/`` of a run still in flight, started by any process, survives: wiping it
    crashes that run when it writes its artifacts and leaves nothing to inspect afterwards.
    """
    art = _safe_artifacts_target(workspace)
    if art is None:
        return
    with target_lock(art):
        _wipe_target(art)


def artifacts_reset_preview(workspace: Path) -> list[Path]:
    """Paths :func:`reset_artifacts_dir` would delete, without touching the disk.

    A ``target`` that escapes the workspace is refused by the reset, so it previews as nothing.
    """
    ws = workspace.resolve()
    target = ws / "target"
    if target.is_symlink():
        return [target]
    try:
        resolved = target.resolve()
        resolved.relative_to(ws)
    except (OSError, ValueError):
        return []
    if resolved.is_dir():
        return _wipe_candidates(resolved, inflight_run_names(resolved))
    return [resolved] if resolved.exists() else []
