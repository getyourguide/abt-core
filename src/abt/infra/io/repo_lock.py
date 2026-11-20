"""Portable, zero-dependency file lock shared by git-tools' writers and readers.

Used by `git_clone`'s worktree rebuild (abt-git-tools) and the read tools that run
subprocesses against the same worktree (abt.packages.tool_exec), so a rebuild can't
be observed mid-flight. Lives here rather than in abt-git-tools because tool_exec is
a dependency of abt-git-tools, not the reverse.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import time
from collections.abc import Iterator
from pathlib import Path

_LOCK_TIMEOUT = float(os.environ.get("ABT_GIT_CLONE_LOCK_TIMEOUT", "60"))
_LOCK_STALE_SECONDS = float(os.environ.get("ABT_GIT_LOCK_STALE_SECONDS", "300"))
# A directory name is limited to 255 bytes; the lock adds a ".lock-" prefix to the same name.
MAX_REPO_NAME_BYTES = 200


def _lock_is_stale(lock_dir: Path) -> bool:
    pid_file = lock_dir / "pid"
    try:
        pid_text = pid_file.read_text()
    except FileNotFoundError:
        pid_text = None
    except OSError:
        return True
    if pid_text is not None:
        try:
            os.kill(int(pid_text.strip()), 0)
            return False
        except (OSError, ValueError):
            return True
    # No pid file — fall back to mtime age. Single guarded stat() call: a separate
    # exists()-then-stat() would race the lock's own release between the two calls.
    try:
        age = time.time() - lock_dir.stat().st_mtime
    except FileNotFoundError:
        return False
    return age > _LOCK_STALE_SECONDS


def _clear_stale_lock(lock_dir: Path) -> None:
    if _lock_is_stale(lock_dir):
        shutil.rmtree(lock_dir, ignore_errors=True)


def _cannot_lock(repo_name: str, exc: OSError) -> ValueError:
    """Lock creation failed (read-only or full disk, permissions): the same error type as a bad name, so every
    caller reports it instead of raising. ``strerror`` only, as the exception text names a host path."""
    return ValueError(f"cannot take the repo lock for {repo_name!r}: {exc.strerror or 'filesystem error'}.")


def acquire_repo_lock(repos_root: Path, repo_name: str, *, timeout: float | None = None) -> Path:
    """Acquire the mutex for *repo_name* under *repos_root*. Returns the lock dir.

    Atomic ``mkdir`` — portable, no extra dependency. Stale locks (owning PID dead,
    or no PID file and older than ``ABT_GIT_LOCK_STALE_SECONDS``) are cleared before
    each attempt so a crashed holder can't wedge every future caller.

    ``repo_name`` must be a single path component — the local, encoded directory
    name ``git_clone`` returns (``owner___name``, no slash), not a raw ``owner/name``
    slug. Enforced here because the lock dir is later ``shutil.rmtree``'d, and this
    is reachable tool-side from model-supplied arguments (``run_in_repo``/
    ``deepen_clone``): a ``/`` or ``..`` segment could point that outside
    ``repos_root``.
    """
    if (
        "/" in repo_name
        or "\\" in repo_name
        or "\0" in repo_name
        or repo_name in ("", ".", "..")
        or len(repo_name.encode(errors="replace")) > MAX_REPO_NAME_BYTES
    ):
        shown = repo_name if len(repo_name) <= 80 else f"{repo_name[:80]}..."
        raise ValueError(
            f"invalid repo_name {shown!r}: expected the local repo_name clone "
            "returned (e.g. 'owner___name'), not a path or an 'owner/name' slug."
        )
    try:
        repos_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _cannot_lock(repo_name, exc) from exc
    lock_dir = repos_root / f".lock-{repo_name}"
    limit = timeout if timeout is not None else _LOCK_TIMEOUT
    deadline = time.monotonic() + limit
    while True:
        _clear_stale_lock(lock_dir)
        try:
            lock_dir.mkdir()
            (lock_dir / "pid").write_text(str(os.getpid()))
            return lock_dir
        except FileExistsError as exc:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"Could not acquire repo lock for {repo_name!r} within {limit}s. "
                    "Another process may be using the same repo. Try again shortly."
                ) from exc
            time.sleep(0.1)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Could not acquire repo lock for {repo_name!r}") from exc
                time.sleep(0.1)
            else:
                raise _cannot_lock(repo_name, exc) from exc


def release_repo_lock(lock_dir: Path) -> None:
    shutil.rmtree(lock_dir, ignore_errors=True)


@contextlib.contextmanager
def repo_lock(repos_root: Path, repo_name: str, *, timeout: float | None = None) -> Iterator[None]:
    """Context-manager form of :func:`acquire_repo_lock`/:func:`release_repo_lock`."""
    lock_dir = acquire_repo_lock(repos_root, repo_name, timeout=timeout)
    try:
        yield
    finally:
        release_repo_lock(lock_dir)
