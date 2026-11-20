"""Stage a plan in a throwaway copy of the project; touch the real project only after approval.

Every plan is written and compiled in a copy, so declining, failing or killing the process leaves the real
project as it was. Applying re-checks that each file still matches what the plan was made against, then
writes each file atomically (temp file in the same directory, then rename).
"""

from __future__ import annotations

import glob
import itertools
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import yaml

from abt.exceptions import AbtError


class StageError(AbtError):
    """The plan could not be staged or applied. The real project was not left half-written."""


#: Directories that are local state, not project source. Keeping them out keeps the copy small and stops a
#: staged compile from reading or writing caches of the real project.
_STAGE_IGNORE = shutil.ignore_patterns(
    ".git",
    ".venv",
    "venv",
    "target",
    "logs",
    "node_modules",
    "__pycache__",
    ".claude",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".gitignore",  # the copy gets its own, so it stays out of `git status` (abt never reads it)
)


@dataclass(frozen=True)
class PlannedChange:
    """One file a plan wants to write. *original* is what the real file held when the plan was made."""

    target: Path
    original: bytes | None
    new: str

    @property
    def changed(self) -> bool:
        return self.original is None or self.original != self.new.encode("utf-8")


#: Written into every copy so a later run can tell a copy it made (and whose run was killed) from any other folder.
_STAGE_MARKER = ".abt-scaffold-run"

#: A leftover copy must be at least this old before it is removed, so a run on another machine that shares the
#: folder is never mistaken for a dead one.
_STALE_AFTER_SECONDS = 600


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, but belongs to someone else
    return True


def _remove_stale_copies(parent: Path, prefix: str) -> None:
    """Remove copies a hard-killed run left next to the project.

    Only a folder with our marker file, owned by a process that no longer exists and old enough, is touched.
    """
    try:
        candidates = list(parent.glob(f"{glob.escape(prefix)}*"))
    except OSError:
        return
    for candidate in candidates:
        marker = candidate / _STAGE_MARKER
        try:
            if not marker.is_file() or time.time() - marker.stat().st_mtime < _STALE_AFTER_SECONDS:
                continue
            if _process_alive(int(marker.read_text().strip())):
                continue
        except (OSError, ValueError):
            continue
        shutil.rmtree(candidate, ignore_errors=True)


def _remove_stale_temps(directory: Path) -> None:
    """Remove ``.<name>.<id>.abt-tmp`` files a hard-killed apply left in *directory*."""
    with suppress(OSError):
        for tmp in directory.glob(".*.abt-tmp"):
            if time.time() - tmp.stat().st_mtime >= _STALE_AFTER_SECONDS:
                tmp.unlink(missing_ok=True)


def _relative_paths_outside(root: Path) -> list[str]:
    """Values under ``paths:`` in abt.yaml that are relative and climb out of the project (``../shared``)."""
    try:
        config = yaml.safe_load((root / "abt.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    paths = config.get("paths") if isinstance(config, dict) else None
    if not isinstance(paths, dict):
        return []
    values = [item for v in paths.values() for item in (v if isinstance(v, list) else [v])]
    return [v for v in values if isinstance(v, str) and not Path(v).is_absolute() and ".." in Path(v).parts]


def _climb_depth(paths: list[str]) -> int:
    """How many levels up the deepest of *paths* climbs (``../../x`` is 2)."""
    return max((len(list(itertools.takewhile(lambda part: part == "..", Path(v).parts))) for v in paths), default=0)


def _temp_stage_dir(root: Path) -> tuple[Path, Path]:
    """A copy location under the system temp folder for a project whose parent can't be written to.

    When ``abt.yaml`` climbs out of the project (``../shared``), the temp folder mirrors the project's real
    ancestors as far as it climbs: each level holds a symlink to every entry the real folder has, so those
    paths resolve to the same files they do for the real project.
    """
    workdir = Path(tempfile.mkdtemp(prefix="abt-scaffold-"))
    ancestors = list(root.parents)[: _climb_depth(_relative_paths_outside(root))]
    if not ancestors:
        return workdir, workdir / "project"
    stage_dirs = [workdir]
    for ancestor in reversed(ancestors[:-1]):
        stage_dirs.append(stage_dirs[-1] / ancestor.name)
    stage_dirs.reverse()  # stage_dirs[k] now mirrors ancestors[k], nearest first
    for stage_dir, ancestor, child in zip(stage_dirs, ancestors, [root, *ancestors], strict=False):
        stage_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            for entry in ancestor.iterdir():
                if entry.name != child.name:
                    with suppress(OSError):
                        (stage_dir / entry.name).symlink_to(entry)
    return workdir, stage_dirs[0] / root.name


def _new_stage_dir(root: Path) -> tuple[Path, Path]:
    """``(directory to delete afterwards, directory to copy the project into)``.

    The copy goes next to the project, in the same parent, so a path such as ``../shared_handlers`` in
    ``abt.yaml`` resolves to the same place it does for the real project. A parent that can't be written to
    falls back to the system temp folder (see :func:`_temp_stage_dir`).
    """
    prefix = f".{root.name}-abt-scaffold-"
    _remove_stale_copies(root.parent, prefix)
    try:
        sibling = Path(tempfile.mkdtemp(dir=root.parent, prefix=prefix))
    except OSError:
        return _temp_stage_dir(root)
    (sibling / _STAGE_MARKER).write_text(str(os.getpid()), encoding="utf-8")
    return sibling, sibling


@contextmanager
def staging_copy(root: Path) -> Iterator[Path]:
    """A copy of the project to check a plan in, removed on exit."""
    cleanup, project = _new_stage_dir(root)
    try:
        try:
            shutil.copytree(root, project, ignore=_STAGE_IGNORE, symlinks=True, dirs_exist_ok=True)
            (project / ".gitignore").write_text("*\n", encoding="utf-8")
        except (OSError, shutil.Error) as exc:
            raise StageError(
                f"could not copy the project to check the plan in: {exc}", code="E_SCAFFOLD_STAGE"
            ) from exc
        yield project
    finally:
        shutil.rmtree(cleanup, ignore_errors=True)


@contextmanager
def preserved_environ() -> Iterator[None]:
    """Restore ``os.environ`` after a compile in the copy.

    Compiling publishes the project root (``ABT_PROJECT_ROOT`` and friends) process-wide. Left alone, those
    would point at a directory that is about to be deleted.
    """
    saved: dict[str, str] = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def revert_staged(stage: Path, backup: dict[Path, bytes | None]) -> None:
    """Undo :func:`stage_changes`: put original bytes back, delete files that didn't exist before, and remove
    directories left empty by that (e.g. a ``triggers/`` created for this attempt) — a failed or declined
    attempt leaves no trace in the copy."""
    stage_res = stage.resolve()
    emptied: set[Path] = set()
    for target, original in backup.items():
        if original is None:
            emptied.add(target.parent)
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(original)
    for d in emptied:
        while d != stage_res:
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent


def stage_changes(root: Path, stage: Path, changes: Sequence[PlannedChange]) -> dict[Path, bytes | None]:
    """Write *changes* into the staged copy. Returns what each staged file held before, for :func:`revert_staged`.

    A disk error raises :class:`StageError` and leaves the copy as it was.
    """
    root_res = root.resolve()
    backup: dict[Path, bytes | None] = {}
    try:
        for change in changes:
            dest = stage / change.target.relative_to(root_res)
            dest.parent.mkdir(parents=True, exist_ok=True)
            backup[dest] = dest.read_bytes() if dest.is_file() else None
            dest.write_bytes(change.new.encode("utf-8"))
    except OSError as exc:
        revert_staged(stage, backup)
        raise StageError(f"Failed to write generated files: {exc}", code="E_SCAFFOLD_STAGE") from exc
    except BaseException:
        revert_staged(stage, backup)
        raise
    return backup


def _read_original(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def restore_originals(changes: Sequence[PlannedChange], created_dirs: Sequence[Path] = ()) -> None:
    """Put every change's original bytes back, delete files that did not exist before, and remove the
    directories an apply created (deepest first, only if empty)."""
    for change in changes:
        if change.original is None:
            change.target.unlink(missing_ok=True)
        else:
            change.target.write_bytes(change.original)
    for directory in sorted(set(created_dirs), key=lambda d: len(d.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            continue


def _make_parents(path: Path) -> list[Path]:
    """Create *path*'s parent directories and return the ones that did not exist before."""
    missing = [p for p in path.parents if not p.exists()]
    path.parent.mkdir(parents=True, exist_ok=True)
    return missing


def apply_changes(changes: Sequence[PlannedChange]) -> list[Path]:
    """Write *changes* to the real project, or raise :class:`StageError` leaving it as it was.

    Refuses when any file changed since the plan was made. Each file is written to a temp file beside it
    (keeping the original's permissions) and renamed into place, so a reader never sees a half-written file.
    Returns the directories it created, which :func:`restore_originals` removes on a later rollback.
    """
    for change in changes:
        if _read_original(change.target) != change.original:
            raise StageError(
                f"{change.target.name} changed while the plan was under review, so nothing was applied. "
                "Run the command again.",
                code="E_SCAFFOLD_STALE",
            )
    created_dirs: list[Path] = []
    temps: list[tuple[Path, PlannedChange]] = []
    replaced: list[PlannedChange] = []
    try:
        for change in changes:
            _remove_stale_temps(change.target.parent)
            created_dirs.extend(_make_parents(change.target))
            tmp = change.target.with_name(f".{change.target.name}.{uuid.uuid4().hex[:8]}.abt-tmp")
            tmp.write_bytes(change.new.encode("utf-8"))
            if change.original is not None:
                shutil.copymode(change.target, tmp)
            temps.append((tmp, change))
        for tmp, change in temps:
            os.replace(tmp, change.target)
            replaced.append(change)
    except BaseException as exc:
        for tmp, _ in temps:
            tmp.unlink(missing_ok=True)
        restore_originals(replaced, created_dirs)
        if isinstance(exc, OSError):
            raise StageError(f"could not write the project files: {exc}", code="E_SCAFFOLD_STAGE") from exc
        raise
    return created_dirs


__all__ = [
    "PlannedChange",
    "StageError",
    "apply_changes",
    "preserved_environ",
    "restore_originals",
    "revert_staged",
    "stage_changes",
    "staging_copy",
]
