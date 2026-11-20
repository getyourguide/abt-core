"""Unit tests for :mod:`abt.infra.io.atomic_write`."""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

import pytest

from abt.infra.io.atomic_write import atomic_dir, atomic_write_bytes, atomic_write_text, safe_resource_name


def test_safe_resource_name_rejects_traversal() -> None:
    with pytest.raises(ValueError, match="invalid"):
        safe_resource_name("../etc/passwd")
    with pytest.raises(ValueError, match="invalid"):
        safe_resource_name("..")
    with pytest.raises(ValueError, match="invalid"):
        safe_resource_name("")


def test_safe_resource_name_rejects_placeholders() -> None:
    with pytest.raises(ValueError, match="invalid"):
        safe_resource_name("…")


def test_safe_resource_name_accepts_valid() -> None:
    assert safe_resource_name("my_workflow") == "my_workflow"
    assert safe_resource_name("  agent_a  ") == "agent_a"


def test_atomic_write_text_creates_file(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file.txt"
    atomic_write_text(target, "hello")
    assert target.read_text(encoding="utf-8") == "hello"


def test_atomic_write_bytes_creates_file(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file.bin"
    atomic_write_bytes(target, b"\x00\xffdata")
    assert target.read_bytes() == b"\x00\xffdata"
    assert [p.name for p in target.parent.iterdir()] == ["file.bin"]


def test_atomic_write_bytes_keeps_old_content_until_the_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    target = tmp_path / "file.bin"
    target.write_bytes(b"old")
    seen: list[bytes] = []
    real_replace = os.replace

    def spy(src: object, dst: object) -> None:
        seen.append(Path(str(dst)).read_bytes())
        assert Path(str(src)).read_bytes() == b"new"
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    atomic_write_bytes(target, b"new")

    assert seen == [b"old"]
    assert target.read_bytes() == b"new"


def _siblings(dest: Path) -> list[str]:
    return sorted(p.name for p in dest.parent.iterdir() if p != dest)


def test_atomic_dir_publishes_the_staged_directory(tmp_path: Path) -> None:
    dest = tmp_path / "nested" / "out"
    with atomic_dir(dest) as staging:
        (staging / "a.md").write_text("a", encoding="utf-8")
        assert not dest.exists()

    assert (dest / "a.md").read_text(encoding="utf-8") == "a"
    assert _siblings(dest) == []


def test_atomic_dir_replaces_a_previous_directory_whole(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    (dest / "sub").mkdir(parents=True)
    (dest / "sub" / "stale.md").write_text("old", encoding="utf-8")

    with atomic_dir(dest) as staging:
        (staging / "new.md").write_text("new", encoding="utf-8")

    assert [p.name for p in dest.iterdir()] == ["new.md"]
    assert _siblings(dest) == []


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_atomic_dir_replaces_a_file_or_symlink_in_the_way(tmp_path: Path, kind: str) -> None:
    dest = tmp_path / "out"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "untouched.md").write_text("x", encoding="utf-8")
    if kind == "file":
        dest.write_text("x", encoding="utf-8")
    else:
        dest.symlink_to(elsewhere, target_is_directory=True)

    with atomic_dir(dest) as staging:
        (staging / "new.md").write_text("new", encoding="utf-8")

    assert not dest.is_symlink()
    assert [p.name for p in dest.iterdir()] == ["new.md"]
    assert (elsewhere / "untouched.md").is_file()


def test_atomic_dir_failure_keeps_the_previous_directory(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "keep.md").write_text("old", encoding="utf-8")

    with pytest.raises(RuntimeError, match="boom"):
        with atomic_dir(dest) as staging:
            (staging / "half.md").write_text("x", encoding="utf-8")
            raise RuntimeError("boom")

    assert [p.name for p in dest.iterdir()] == ["keep.md"]
    assert _siblings(dest) == []


def test_atomic_dir_retries_when_another_publisher_lands_between_the_renames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our old dest is moved aside, then a sibling publishes into the gap: ours must still end up in place."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "old.md").write_text("old", encoding="utf-8")
    real_rename = os.rename
    landed = False

    def sibling_lands_after_the_old_dest_moves_aside(src: object, dst: object) -> None:
        nonlocal landed
        real_rename(src, dst)
        if not landed and Path(str(dst)).name.endswith(".old"):
            landed = True
            with atomic_dir(dest) as other:
                (other / "sibling.md").write_text("sibling", encoding="utf-8")

    monkeypatch.setattr(os, "rename", sibling_lands_after_the_old_dest_moves_aside)
    with atomic_dir(dest) as staging:
        (staging / "ours.md").write_text("ours", encoding="utf-8")

    assert landed
    assert [p.name for p in dest.iterdir()] == ["ours.md"]
    assert _siblings(dest) == []


def test_atomic_dir_retries_when_another_publisher_already_moved_dest_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "old.md").write_text("old", encoding="utf-8")
    real_rename = os.rename
    gone = False

    def sibling_removes_dest_first(src: object, dst: object) -> None:
        nonlocal gone
        if not gone and Path(str(dst)).name.endswith(".old"):
            gone = True
            real_rename(src, tmp_path / "taken-by-sibling")
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", sibling_removes_dest_first)
    with atomic_dir(dest) as staging:
        (staging / "ours.md").write_text("ours", encoding="utf-8")

    assert gone
    assert [p.name for p in dest.iterdir()] == ["ours.md"]


def test_atomic_dir_overlapping_writers_leave_one_complete_directory(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    errors: list[BaseException] = []

    def write(i: int) -> None:
        try:
            for _ in range(20):
                with atomic_dir(dest) as staging:
                    for name in ("a.md", "b.md", "c.md"):
                        (staging / name).write_text(str(i), encoding="utf-8")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert sorted(p.name for p in dest.iterdir()) == ["a.md", "b.md", "c.md"]
    assert len({(dest / n).read_text(encoding="utf-8") for n in ("a.md", "b.md", "c.md")}) == 1
    assert _siblings(dest) == []


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_atomic_writes_give_a_new_file_the_umask_default_not_mkstemps_0600(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    try:
        atomic_write_text(tmp_path / "t.txt", "x")
        atomic_write_bytes(tmp_path / "b.bin", b"x")
    finally:
        os.umask(old_umask)

    assert _mode(tmp_path / "t.txt") == 0o644
    assert _mode(tmp_path / "b.bin") == 0o644


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize("mode", [0o640, 0o755, 0o600])
def test_atomic_writes_keep_the_mode_of_the_file_they_replace(tmp_path: Path, mode: int) -> None:
    text, binary = tmp_path / "t.txt", tmp_path / "b.bin"
    text.write_text("old", encoding="utf-8")
    binary.write_bytes(b"old")
    text.chmod(mode)
    binary.chmod(mode)

    atomic_write_text(text, "new")
    atomic_write_bytes(binary, b"new")

    assert _mode(text) == mode
    assert _mode(binary) == mode


def test_atomic_dir_sweeps_staging_left_by_a_killed_process_but_not_a_live_writers(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    old = time.time() - 2 * 3600
    stale_tmp, stale_old = tmp_path / ".out.deadbeef.tmp", tmp_path / ".out.deadbeef.old"
    live = tmp_path / ".out.cafef00d.tmp"
    unrelated = tmp_path / ".other.deadbeef.tmp"
    for d in (stale_tmp, stale_old, live, unrelated):
        d.mkdir()
        (d / "f").write_text("x", encoding="utf-8")
    for d in (stale_tmp, stale_old, unrelated):
        os.utime(d, (old, old))

    with atomic_dir(dest) as staging:
        (staging / "new.md").write_text("new", encoding="utf-8")

    assert not stale_tmp.exists()
    assert not stale_old.exists()
    assert live.exists()  # recent: may belong to a writer that is still building
    assert unrelated.exists()  # another destination's staging is never ours to remove


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize(("umask", "expected"), [(0o022, 0o644), (0o077, 0o600), (0o002, 0o664)])
def test_atomic_writes_give_a_new_file_the_umask_default(tmp_path: Path, umask: int, expected: int) -> None:
    old_umask = os.umask(umask)
    try:
        atomic_write_text(tmp_path / "t.txt", "x")
        atomic_write_bytes(tmp_path / "b.bin", b"x")
    finally:
        os.umask(old_umask)

    assert _mode(tmp_path / "t.txt") == expected
    assert _mode(tmp_path / "b.bin") == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_atomic_writes_create_mode_makes_a_new_file_tighter_than_the_umask(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    try:
        atomic_write_text(tmp_path / "t.txt", "x", mode=0o600)
        atomic_write_bytes(tmp_path / "b.bin", b"x", mode=0o600)
    finally:
        os.umask(old_umask)

    assert _mode(tmp_path / "t.txt") == 0o600
    assert _mode(tmp_path / "b.bin") == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_atomic_writes_mode_replaces_the_mode_of_the_file_it_replaces(tmp_path: Path) -> None:
    for name, mode in (("t.txt", 0o644), ("b.bin", 0o666)):
        (tmp_path / name).write_text("old", encoding="utf-8")
        (tmp_path / name).chmod(mode)

    atomic_write_text(tmp_path / "t.txt", "x", mode=0o600)
    atomic_write_bytes(tmp_path / "b.bin", b"x", mode=0o600)

    assert _mode(tmp_path / "t.txt") == 0o600
    assert _mode(tmp_path / "b.bin") == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_atomic_writes_with_a_mode_work_on_a_filesystem_that_refuses_chmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", refuse)
    old_umask = os.umask(0o022)
    try:
        atomic_write_text(tmp_path / "t.txt", "x", mode=0o600)
    finally:
        os.umask(old_umask)

    assert (tmp_path / "t.txt").read_text(encoding="utf-8") == "x"
    assert _mode(tmp_path / "t.txt") == 0o600
