"""Tests for the shared repo lock (abt.infra.io.repo_lock).

Shared by `clone`'s worktree-rebuild path (abt-git-tools) and the read/investigation
tools (repo_search/file_read/etc. in abt.packages.tool_exec) — see module docstring
for why a concurrent rebuild racing a concurrent read needs this.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from abt.infra.io.repo_lock import acquire_repo_lock, release_repo_lock, repo_lock


def test_acquire_and_release_round_trip(tmp_path: Path) -> None:
    lock_dir = acquire_repo_lock(tmp_path, "acme___repo")
    assert lock_dir.is_dir()
    assert (lock_dir / "pid").read_text().strip() == str(os.getpid())
    release_repo_lock(lock_dir)
    assert not lock_dir.exists()


def test_context_manager_releases_on_exception(tmp_path: Path) -> None:
    lock_dir = tmp_path / ".lock-acme___repo"
    try:
        with repo_lock(tmp_path, "acme___repo"):
            assert lock_dir.is_dir()
            raise ValueError("boom")
    except ValueError:
        pass
    assert not lock_dir.exists()


def test_second_acquire_blocks_until_release(tmp_path: Path) -> None:
    """A held lock blocks a concurrent acquire for the same repo_name; releasing it
    unblocks the waiter (not a hang, not a spurious immediate success)."""
    first = acquire_repo_lock(tmp_path, "acme___repo")
    acquired_second = threading.Event()

    def waiter() -> None:
        second = acquire_repo_lock(tmp_path, "acme___repo", timeout=5)
        acquired_second.set()
        release_repo_lock(second)

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.2)
    assert not acquired_second.is_set(), "second acquire must not succeed while first holds the lock"
    release_repo_lock(first)
    t.join(timeout=5)
    assert acquired_second.is_set()


def test_acquire_times_out_when_lock_never_released(tmp_path: Path) -> None:
    acquire_repo_lock(tmp_path, "acme___repo")  # never released
    try:
        acquire_repo_lock(tmp_path, "acme___repo", timeout=0.3)
        raise AssertionError("expected TimeoutError")
    except TimeoutError:
        pass


def test_stale_lock_from_dead_pid_is_cleared(tmp_path: Path) -> None:
    lock_dir = tmp_path / ".lock-acme___repo"
    lock_dir.mkdir()
    # A PID essentially guaranteed not to be alive.
    (lock_dir / "pid").write_text("999999999")
    new_lock = acquire_repo_lock(tmp_path, "acme___repo", timeout=5)
    assert new_lock == lock_dir
    assert new_lock.is_dir()
    release_repo_lock(new_lock)


def test_stale_lock_by_age_without_pid_file_is_cleared(tmp_path: Path) -> None:
    lock_dir = tmp_path / ".lock-acme___repo"
    lock_dir.mkdir()
    old = time.time() - 10_000
    os.utime(lock_dir, (old, old))
    new_lock = acquire_repo_lock(tmp_path, "acme___repo", timeout=5)
    assert new_lock.is_dir()
    release_repo_lock(new_lock)


def test_lock_dir_vanishing_right_before_stat_does_not_raise(tmp_path: Path) -> None:
    """Regression pin for the mtime-age fallback's `lock_dir.stat()` call: if the
    lock's own holder releases it in the instant before this call runs (confirmed to
    happen under real contention once every read tool started sharing this lock, not
    merely theoretical), `.stat()` must not raise an uncaught `FileNotFoundError` out
    of `_lock_is_stale`. No pid file, so this exercises the mtime-age branch
    specifically. `Path.stat` is patched to delete `lock_dir` immediately before the
    real syscall runs, so the real, unmodified `.stat()` call is what raises —
    exercising the actual guard, not a substitute for it.
    """
    from abt.infra.io.repo_lock import _lock_is_stale

    lock_dir = tmp_path / ".lock-acme___repo"
    lock_dir.mkdir()  # no "pid" file — forces the mtime-age fallback branch

    real_stat = Path.stat

    def vanish_then_stat(self: Path, *a: object, **kw: object) -> os.stat_result:
        if self == lock_dir:
            lock_dir.rmdir()
        return real_stat(self, *a, **kw)

    with patch.object(Path, "stat", vanish_then_stat):
        assert _lock_is_stale(lock_dir) is False


def test_acquire_rejects_repo_name_with_slash(tmp_path: Path) -> None:
    """`repo_name` must be the local, encoded directory name `clone` returns
    (`owner___name`), never a raw `owner/name` slug or a path — the lock dir is
    later `shutil.rmtree`'d, and this is reachable from model-supplied tool
    arguments (`run_in_repo`/`deepen_clone`)."""
    for bad in ("getyourguide/my-repo-name", "../escape", "a/../../b", "a\\b"):
        try:
            acquire_repo_lock(tmp_path, bad)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_acquire_rejects_dot_and_dotdot_and_empty(tmp_path: Path) -> None:
    for bad in ("", ".", ".."):
        try:
            acquire_repo_lock(tmp_path, bad)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_acquire_allows_dotted_repo_names(tmp_path: Path) -> None:
    """Dots elsewhere in the name are legitimate (`socket.io`, `next.js`) — only the
    exact strings "." and ".." are rejected, not names that merely contain a dot."""
    lock_dir = acquire_repo_lock(tmp_path, "acme___socket.io")
    assert lock_dir.is_dir()
    release_repo_lock(lock_dir)


def test_concurrent_acquire_different_repos_do_not_block_each_other(tmp_path: Path) -> None:
    results: dict[str, float] = {}

    def worker(name: str) -> None:
        with repo_lock(tmp_path, name):
            time.sleep(0.2)
        results[name] = time.time()

    start = time.time()
    threads = [threading.Thread(target=worker, args=(f"repo-{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    elapsed = max(results.values()) - start
    assert elapsed < 1.0, f"different repos serialized unexpectedly (took {elapsed:.2f}s)"


@pytest.mark.parametrize("name", ["a" * 300, "a" * 201, "x\0y", "", ".", "..", "a/b", "a\\b"])
def test_a_name_that_is_not_one_short_component_is_refused_before_anything_is_created(
    tmp_path: Path, name: str
) -> None:
    """Every caller gets this: a long name would otherwise fail in mkdir with an uncaught OSError."""
    with pytest.raises(ValueError, match="invalid repo_name"):
        acquire_repo_lock(tmp_path, name)

    assert not list(tmp_path.iterdir())


def test_the_longest_accepted_name_can_be_locked(tmp_path: Path) -> None:
    release_repo_lock(acquire_repo_lock(tmp_path, "a" * 200))


def test_a_lock_that_cannot_be_created_is_a_value_error_without_the_host_path(tmp_path: Path) -> None:
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(ValueError, match="cannot take the repo lock") as info:
            acquire_repo_lock(tmp_path, "acme___repo")
    finally:
        tmp_path.chmod(0o700)

    assert str(tmp_path) not in str(info.value)
