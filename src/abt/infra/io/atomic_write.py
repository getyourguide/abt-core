"""Atomic file writes and safe resource-name validation (single choke point)."""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import stat
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

#: ``rename(2)`` onto a path that is a non-empty directory, a file or a symlink fails with one of these.
_RENAME_BLOCKED = (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR, errno.EISDIR)
#: A staging or moved-aside directory older than this was left by a killed process, not a live writer
#: (a build takes seconds); the next ``atomic_dir`` on the same destination removes it.
_STALE_STAGING_SECONDS = 3600.0


def safe_resource_name(name: str, *, label: str = "resource") -> str:
    """Reject path traversal, placeholders, and empty resource names."""
    s = str(name or "").strip()
    if not s or "/" in s or "\\" in s or s in (".", ".."):
        raise ValueError(f"invalid {label} name: {name!r}")
    if s in {"…", "...", "-", "—"}:
        raise ValueError(f"invalid {label} name: {name!r}")
    return s


def _create_exclusive(path: Path, *, binary: bool, mode: int | None) -> IO[Any]:
    """Create *path* (it must not exist) for writing.

    Without *mode* the file gets the umask default, like any file Python creates. An explicit mode
    is only for content that must be tighter than that.
    """
    if mode is None:
        return open(path, "xb" if binary else "x", encoding=None if binary else "utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    return os.fdopen(fd, "wb" if binary else "w", encoding=None if binary else "utf-8")


def _write_atomically(path: Path, body: str | bytes, *, mode: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    # Not ``tempfile.mkstemp``: it always creates the file 0600, so replacing a 0644 file (``manifest.json``,
    # a file ``abt lint`` rewrites) would silently tighten it.
    try:
        with _create_exclusive(tmp_path, binary=isinstance(body, bytes), mode=mode) as fh:
            if hasattr(os, "fchmod"):
                if mode is not None:
                    # Created with *mode* less the umask, so never wider than asked: this only restores bits the umask
                    # took. vfat, exFAT, CIFS and some FUSE mounts refuse chmod, and the write must still work.
                    with contextlib.suppress(OSError):
                        os.fchmod(fh.fileno(), mode)
                else:
                    with contextlib.suppress(FileNotFoundError):
                        os.fchmod(fh.fileno(), stat.S_IMODE(path.stat().st_mode))
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, body: str, *, mode: int | None = None) -> None:
    """Write *body* to *path* atomically with fsync.

    The file keeps the mode of the one it replaces and a new file gets the umask default. With *mode* the file
    ends up with exactly that mode, new or replaced (pass ``0o600`` for content that must stay private).
    """
    _write_atomically(path, body, mode=mode)


def atomic_write_bytes(path: Path, body: bytes, *, mode: int | None = None) -> None:
    """Write *body* to *path* atomically with fsync; mode handling as in :func:`atomic_write_text`."""
    _write_atomically(path, body, mode=mode)


def _discard(path: Path) -> None:
    with contextlib.suppress(OSError):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


def _publish_dir(staging: Path, dest: Path) -> None:
    """Move *staging* to *dest*, replacing whatever is there; safe against concurrent publishers.

    ``rename(2)`` only replaces an empty directory, so the existing *dest* is moved aside first. If another
    publisher already did, or landed its own directory in between, the rename is retried: every failed
    attempt means someone else made progress (so the loop ends, and any other error propagates), and
    *dest* always ends up as one complete directory.
    """
    while True:
        try:
            os.rename(staging, dest)
            return
        except OSError as exc:
            if exc.errno not in _RENAME_BLOCKED:
                raise
        aside = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.old")
        try:
            os.rename(dest, aside)
        except FileNotFoundError:
            continue
        _discard(aside)


def _sweep_stale_staging(dest: Path) -> None:
    cutoff = time.time() - _STALE_STAGING_SECONDS
    for leftover in (*dest.parent.glob(f".{dest.name}.*.tmp"), *dest.parent.glob(f".{dest.name}.*.old")):
        with contextlib.suppress(OSError):
            if leftover.lstat().st_mtime < cutoff:
                _discard(leftover)


@contextlib.contextmanager
def atomic_dir(dest: Path, *, mode: int = 0o777) -> Iterator[Path]:
    """Yield a staging directory (created with *mode*, less the umask) that replaces *dest* when the block exits cleanly.

    A *dest* parent that has to be created gets *mode* too, so a private tree is not left under an open directory.

    Overlapping writers (``abt watch`` dispatches, concurrent ``abt compile`` processes) never see or
    delete each other's half-built output, and a failure leaves the previous *dest* untouched.
    """
    dest.parent.mkdir(mode=mode, parents=True, exist_ok=True)
    _sweep_stale_staging(dest)
    staging = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    staging.mkdir(mode=mode)
    try:
        yield staging
        _publish_dir(staging, dest)
    finally:
        _discard(staging)


__all__ = ["atomic_dir", "atomic_write_bytes", "atomic_write_text", "safe_resource_name"]
