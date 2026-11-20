"""Unit tests for ``abt_packages.lock.yml`` read/write."""

from __future__ import annotations

from pathlib import Path

from abt.packages.lockfile import (
    LOCK_FILENAME,
    LockedPackage,
    compute_source_hash,
    load_package_lock,
    write_package_lock,
)


def test_compute_source_hash_stable_and_sensitive() -> None:
    a = compute_source_hash("packages:\n  - git: x\n")
    b = compute_source_hash("packages:\n  - git: x\n")
    c = compute_source_hash("packages:\n  - git: y\n")
    assert a == b
    assert a != c


def test_load_package_lock_missing_returns_none(tmp_path: Path) -> None:
    assert load_package_lock(tmp_path) is None


def test_write_then_load_round_trips(tmp_path: Path) -> None:
    packages = [
        LockedPackage(git_url="https://example.com/a.git", subdirectory=None, resolved_sha="a" * 40),
        LockedPackage(git_url="https://example.com/mono.git", subdirectory="packages/tool", resolved_sha="b" * 40),
    ]
    write_package_lock(tmp_path, source_hash="deadbeef", packages=packages)
    assert (tmp_path / LOCK_FILENAME).is_file()

    lock = load_package_lock(tmp_path)
    assert lock is not None
    assert lock.source_hash == "deadbeef"
    assert len(lock.packages) == 2
    found = lock.find(git_url="https://example.com/a.git", subdirectory=None)
    assert found is not None
    assert found.resolved_sha == "a" * 40
    assert lock.find(git_url="https://example.com/nope.git", subdirectory=None) is None


def test_find_distinguishes_by_subdirectory(tmp_path: Path) -> None:
    packages = [
        LockedPackage(git_url="https://example.com/mono.git", subdirectory="packages/a", resolved_sha="a" * 40),
        LockedPackage(git_url="https://example.com/mono.git", subdirectory="packages/b", resolved_sha="b" * 40),
    ]
    write_package_lock(tmp_path, source_hash="h", packages=packages)
    lock = load_package_lock(tmp_path)
    assert lock is not None
    a = lock.find(git_url="https://example.com/mono.git", subdirectory="packages/a")
    b = lock.find(git_url="https://example.com/mono.git", subdirectory="packages/b")
    assert a is not None and a.resolved_sha == "a" * 40
    assert b is not None and b.resolved_sha == "b" * 40


def test_load_package_lock_malformed_yaml_returns_none(tmp_path: Path) -> None:
    (tmp_path / LOCK_FILENAME).write_text("{ bad yaml", encoding="utf-8")
    assert load_package_lock(tmp_path) is None


def test_load_package_lock_skips_incomplete_entries(tmp_path: Path) -> None:
    (tmp_path / LOCK_FILENAME).write_text(
        "source_hash: h\npackages:\n  - git: https://example.com/a.git\n  - resolved_sha: onlysha\n",
        encoding="utf-8",
    )
    lock = load_package_lock(tmp_path)
    assert lock is not None
    assert lock.packages == ()


def test_dest_name_round_trips(tmp_path: Path) -> None:
    packages = [
        LockedPackage(git_url="https://example.com/a.git", subdirectory=None, resolved_sha="a" * 40, dest_name="a"),
    ]
    write_package_lock(tmp_path, source_hash="h", packages=packages)
    lock = load_package_lock(tmp_path)
    assert lock is not None
    found = lock.find(git_url="https://example.com/a.git", subdirectory=None)
    assert found is not None
    assert found.dest_name == "a"


def test_load_package_lock_missing_dest_name_defaults_to_none(tmp_path: Path) -> None:
    (tmp_path / LOCK_FILENAME).write_text(
        "source_hash: h\npackages:\n  - git: https://example.com/a.git\n    resolved_sha: " + "a" * 40 + "\n",
        encoding="utf-8",
    )
    lock = load_package_lock(tmp_path)
    assert lock is not None
    found = lock.find(git_url="https://example.com/a.git", subdirectory=None)
    assert found is not None
    assert found.dest_name is None
