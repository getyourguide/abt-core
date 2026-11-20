"""Tests for ``abt.packages.install``."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from abt.packages.errors import IncompatibleAbtCoreVersion
from abt.packages.install import _is_safe_dest_name, _run_checked, install_declared_packages
from abt.packages.lockfile import LockedPackage, compute_source_hash, load_package_lock, write_package_lock


def _with_head_sha(fake: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a fake ``_run_checked`` so ``git rev-parse HEAD`` reads back a full commit id."""

    def run(cmd: list[str], *, cwd: str | None = None) -> Any:
        if "rev-parse" in cmd:
            return f"{_SHA_A}\n"
        return fake(cmd, cwd=cwd)

    return run


def test_install_empty_spec(tmp_path: Path) -> None:
    assert install_declared_packages(tmp_path) == []


def test_clean_refuses_filesystem_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ABT_PACKAGES_DIR", Path(tmp_path.anchor).as_posix())
    with pytest.raises(ValueError, match="ABT_PACKAGES_DIR"):
        install_declared_packages(tmp_path, clean=True)


def test_clean_refuses_project_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ABT_PACKAGES_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="ABT_PACKAGES_DIR"):
        install_declared_packages(tmp_path, clean=True)


def test_install_local_symlink(tmp_path: Path) -> None:
    src = tmp_path / "src_pkg"
    src.mkdir()
    (src / "abt_package.yaml").write_text("name: local_pkg\n", encoding="utf-8")
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"local": "src_pkg"}]}),
        encoding="utf-8",
    )
    out = install_declared_packages(tmp_path)
    assert len(out) == 1
    dest = tmp_path / ".abt_packages" / "local_pkg"
    assert dest.is_symlink()
    assert dest.resolve() == src.resolve()


def test_install_local_copy_when_symlink_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src_pkg"
    src.mkdir()
    (src / "abt_package.yaml").write_text("name: copied\n", encoding="utf-8")
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"local": "src_pkg"}]}),
        encoding="utf-8",
    )

    real_symlink = Path.symlink_to

    def boom(self, *a, **k):
        if self.name == "copied" and str(self).endswith("copied"):
            raise OSError("symlink not supported")
        return real_symlink(self, *a, **k)

    monkeypatch.setattr(Path, "symlink_to", boom)
    out = install_declared_packages(tmp_path)
    assert len(out) == 1
    dest = tmp_path / ".abt_packages" / "copied"
    assert dest.is_dir()
    assert not dest.is_symlink()
    assert (dest / "abt_package.yaml").is_file()


def test_install_local_missing_dir(tmp_path: Path) -> None:
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"local": "nope"}]}),
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError, match="not a directory"):
        install_declared_packages(tmp_path)


def test_install_clean_unlinks_symlinked_abt_packages(tmp_path: Path) -> None:
    real_store = tmp_path / "real_store"
    real_store.mkdir()
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": []}),
        encoding="utf-8",
    )
    link = tmp_path / ".abt_packages"
    link.symlink_to(real_store, target_is_directory=True)
    install_declared_packages(tmp_path, clean=True)
    assert not link.is_symlink()
    assert link.is_dir()


def test_install_git_renames_when_manifest_name_differs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"git": "https://example.com/foo.git", "revision": "main"}]}),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            dest.mkdir(parents=True)
            (dest / "abt_package.yaml").write_text("name: renamed_pkg\n", encoding="utf-8")
            return ""
        elif cmd[0] == "git" and cmd[1] in ("-C", "ls-remote"):
            return ""
        else:
            raise AssertionError(cmd)

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    out = install_declared_packages(tmp_path)
    assert len(out) == 1
    assert out[0].name == "renamed_pkg"
    assert (tmp_path / ".abt_packages" / "renamed_pkg" / "abt_package.yaml").is_file()


def test_run_checked_raises_with_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad_run(*_a, **_k):
        m = MagicMock()
        m.returncode = 1
        m.stderr = "permission denied"
        m.stdout = "out"
        return m

    monkeypatch.setattr("abt.packages.install.subprocess.run", bad_run)
    with pytest.raises(ValueError, match="permission denied"):
        _run_checked(["git", "clone", "x", "y"])


def test_install_git_propagates_run_checked_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"git": "https://example.com/x.git"}]}),
        encoding="utf-8",
    )

    def boom(cmd: list[str], *, cwd: str | None = None) -> None:
        raise ValueError("git said no")

    monkeypatch.setattr("abt.packages.install._run_checked", boom)
    with pytest.raises(ValueError, match="git said no"):
        install_declared_packages(tmp_path)


# ---------------------------------------------------------------------------
# subdirectory support
# ---------------------------------------------------------------------------


def test_spec_subdirectory_parsed(tmp_path: Path) -> None:
    from abt.packages.spec import load_abt_packages_spec

    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "revision": "main",
                        "subdirectory": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    specs = load_abt_packages_spec(tmp_path)
    assert len(specs) == 1
    assert specs[0].subdirectory == "packages/mypkg"


def test_spec_subdirectory_alias_subdir(tmp_path: Path) -> None:
    from abt.packages.spec import load_abt_packages_spec

    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "subdir": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    specs = load_abt_packages_spec(tmp_path)
    assert specs[0].subdirectory == "packages/mypkg"


def test_spec_subdirectory_absolute_rejected(tmp_path: Path) -> None:
    from abt.packages.spec import load_abt_packages_spec

    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"git": "https://example.com/mono.git", "subdirectory": "/etc/passwd"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="absolute"):
        load_abt_packages_spec(tmp_path)


def test_spec_subdirectory_traversal_rejected(tmp_path: Path) -> None:
    from abt.packages.spec import load_abt_packages_spec

    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"git": "https://example.com/mono.git", "subdirectory": "../../etc/passwd"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"\.\.|absolute"):
        load_abt_packages_spec(tmp_path)


def test_install_git_subdirectory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """subdirectory: clones to a temp dir and copies only the sub-path."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "revision": "main",
                        "subdirectory": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "mypkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")
            (sub / "tool.py").write_text("# tool\n", encoding="utf-8")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    out = install_declared_packages(tmp_path)
    assert len(out) == 1
    dest = out[0]
    assert dest.name == "mypkg"
    assert (dest / "tool.py").is_file()
    assert not (dest / "packages").exists()  # only the subdirectory was copied


def test_install_git_subdirectory_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "subdirectory": "packages/nonexistent",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            dest.mkdir(parents=True)

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    with pytest.raises(ValueError, match="not found"):
        install_declared_packages(tmp_path)


def test_install_git_subdirectory_no_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When abt_package.yaml is absent, the subdirectory leaf name is used as the package name."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "subdirectory": "packages/tool-no-manifest",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "tool-no-manifest"
            sub.mkdir(parents=True)
            (sub / "tool.py").write_text("# tool\n", encoding="utf-8")
            # Deliberately NOT writing abt_package.yaml

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    out = install_declared_packages(tmp_path)
    assert len(out) == 1
    # Falls back to the subdirectory leaf name
    assert out[0].name == "tool-no-manifest"


def test_install_mixed_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whole-repo and subdirectory installs can coexist in the same abt_packages.yml."""
    src_local = tmp_path / "local_pkg"
    src_local.mkdir()
    (src_local / "abt_package.yaml").write_text("name: local-tool\n", encoding="utf-8")

    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {"local": "local_pkg"},
                    {
                        "git": "https://example.com/mono.git",
                        "subdirectory": "packages/sub-tool",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "sub-tool"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: sub-tool\n", encoding="utf-8")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    out = install_declared_packages(tmp_path)
    assert len(out) == 2
    names = {p.name for p in out}
    assert "local-tool" in names
    assert "sub-tool" in names


def test_install_git_subdirectory_clean_reinstall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """clean=True removes .abt_packages/ before reinstalling a subdirectory package."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "subdirectory": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    # Pre-populate .abt_packages with a stale entry
    stale = tmp_path / ".abt_packages" / "stale-entry"
    stale.mkdir(parents=True)

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "mypkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    out = install_declared_packages(tmp_path, clean=True)
    assert len(out) == 1
    # Stale entry gone
    assert not stale.exists()


def test_install_git_subdirectory_escaping_symlink_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A symlink inside the subdirectory that points outside the clone root is rejected."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/evil.git",
                        "subdirectory": "packages/evil",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "evil"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: evil\n", encoding="utf-8")
            # Malicious symlink escaping the package root
            (sub / "leak").symlink_to("/etc/passwd")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    with pytest.raises(ValueError, match="points outside"):
        install_declared_packages(tmp_path)


def test_install_git_subdirectory_dangling_symlink_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dangling symlink (target does not exist) raises ValueError, not OSError."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/evil.git",
                        "subdirectory": "packages/dangling",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "dangling"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: dangling\n", encoding="utf-8")
            # Dangling symlink: target does not exist
            (sub / "missing").symlink_to("/nonexistent/path/that/does/not/exist")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    with pytest.raises(ValueError, match="dangling|outside"):
        install_declared_packages(tmp_path)


# ---------------------------------------------------------------------------
# SHA detection and cloning strategy
# ---------------------------------------------------------------------------


def test_looks_like_sha_recognises_full_sha() -> None:
    from abt.packages.install import _looks_like_sha

    assert _looks_like_sha("a" * 40) is True
    assert _looks_like_sha("0123456789abcdef" * 2 + "01234567") is True  # 40 hex chars


def test_looks_like_sha_recognises_short_sha() -> None:
    from abt.packages.install import _looks_like_sha

    assert _looks_like_sha("abc1234") is True  # 7-char short SHA


def test_looks_like_sha_rejects_branch_names() -> None:
    from abt.packages.install import _looks_like_sha

    assert _looks_like_sha("main") is False
    assert _looks_like_sha("release/2.0") is False
    assert _looks_like_sha("v1.2.3") is False


def test_install_git_subdirectory_sha_uses_full_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A SHA revision must trigger a full clone (no --depth=1) then checkout."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "revision": "abc1234",  # short SHA
                        "subdirectory": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        recorded.append(cmd)
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "mypkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    install_declared_packages(tmp_path)

    clone_cmd = next(c for c in recorded if c[0] == "git" and c[1] == "clone")
    # Full clone: must NOT contain --depth
    assert "--depth=1" not in clone_cmd
    assert "--depth" not in clone_cmd
    # No fetch call for SHA path
    assert not any(c[1:3] == ["-C", clone_cmd[-1]] and "fetch" in c for c in recorded)


def test_install_git_subdirectory_branch_uses_shallow_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A branch/tag revision must use --depth=1 for speed."""
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "revision": "main",
                        "subdirectory": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> None:
        recorded.append(cmd)
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "mypkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    install_declared_packages(tmp_path)

    clone_cmd = next(c for c in recorded if c[0] == "git" and c[1] == "clone")
    assert "--depth=1" in clone_cmd


# ---------------------------------------------------------------------------
# lockfile: resolve, write, reuse, --upgrade
# ---------------------------------------------------------------------------

_SHA_A = "1234567890abcdef1234567890abcdef12345678"
_SHA_B = "abcdef1234567890abcdef1234567890abcdef12"


def _write_spec(tmp_path: Path, *, revision: str = "main") -> None:
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {
                        "git": "https://example.com/mono.git",
                        "revision": revision,
                        "subdirectory": "packages/mypkg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _fake_clone_creating_manifest(cmd: list[str], *, cwd: str | None = None) -> str:
    if cmd[0] == "git" and cmd[1] == "clone":
        dest = Path(cmd[-1])
        sub = dest / "packages" / "mypkg"
        sub.mkdir(parents=True)
        (sub / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")
        return ""
    if cmd[0] == "git" and "rev-parse" in cmd:
        return f"{_SHA_A}\n"
    if cmd[0] == "git" and cmd[1] == "ls-remote":
        return f"{_SHA_A}\trefs/heads/main\n"
    return ""


def test_install_git_writes_lockfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    monkeypatch.setattr("abt.packages.install._run_checked", _fake_clone_creating_manifest)
    install_declared_packages(tmp_path)

    lock = load_package_lock(tmp_path)
    assert lock is not None
    entry = lock.find(git_url="https://example.com/mono.git", subdirectory="packages/mypkg")
    assert entry is not None
    assert entry.resolved_sha == _SHA_A


def test_install_reuses_locked_sha_on_rerun(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[
            LockedPackage(git_url="https://example.com/mono.git", subdirectory="packages/mypkg", resolved_sha=_SHA_B)
        ],
    )
    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        recorded.append(cmd)
        return _fake_clone_creating_manifest(cmd, cwd=cwd)

    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    install_declared_packages(tmp_path)

    # Reused the locked SHA (full clone, no shallow --depth/--branch, no fetch by "main").
    clone_cmd = next(c for c in recorded if c[0] == "git" and c[1] == "clone")
    assert "--depth=1" not in clone_cmd
    checkout_cmd = next(c for c in recorded if c[0] == "git" and "checkout" in c)
    assert _SHA_B in checkout_cmd
    assert not any("main" in c for c in recorded)
    # Locked SHA already looks like a SHA, so no ls-remote round-trip was needed.
    assert not any(c[1] == "ls-remote" for c in recorded if c[0] == "git")


def test_install_git_lockfile_matches_actual_clone_not_stale_ls_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock records what `rev-parse HEAD` reads back from the clone, not a
    separate ls-remote guess — so it can't drift if the branch moved mid-install."""

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "mypkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")
            return ""
        if cmd[0] == "git" and "rev-parse" in cmd:
            return f"{_SHA_A}\n"  # what was actually checked out
        if cmd[0] == "git" and cmd[1] == "ls-remote":
            return f"{_SHA_B}\trefs/heads/main\n"  # branch moved after the clone
        return ""

    _write_spec(tmp_path)
    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    install_declared_packages(tmp_path)

    lock = load_package_lock(tmp_path)
    assert lock is not None
    entry = lock.find(git_url="https://example.com/mono.git", subdirectory="packages/mypkg")
    assert entry is not None
    assert entry.resolved_sha == _SHA_A  # not _SHA_B


def test_install_ignores_stale_lock_when_source_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    write_package_lock(
        tmp_path,
        source_hash="stale-hash-from-a-different-abt-packages-yml",
        packages=[
            LockedPackage(git_url="https://example.com/mono.git", subdirectory="packages/mypkg", resolved_sha=_SHA_B)
        ],
    )
    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        recorded.append(cmd)
        return _fake_clone_creating_manifest(cmd, cwd=cwd)

    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    install_declared_packages(tmp_path)

    clone_cmd = next(c for c in recorded if c[0] == "git" and c[1] == "clone")
    assert "--depth=1" in clone_cmd  # fresh resolution: shallow clone by branch name
    assert not any(_SHA_B in c for c in recorded)


def test_install_upgrade_ignores_valid_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[
            LockedPackage(git_url="https://example.com/mono.git", subdirectory="packages/mypkg", resolved_sha=_SHA_B)
        ],
    )
    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        recorded.append(cmd)
        return _fake_clone_creating_manifest(cmd, cwd=cwd)

    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    install_declared_packages(tmp_path, upgrade=True)

    clone_cmd = next(c for c in recorded if c[0] == "git" and c[1] == "clone")
    assert "--depth=1" in clone_cmd  # --upgrade: re-resolved fresh, ignoring the valid lock
    assert not any(_SHA_B in c for c in recorded)


# ---------------------------------------------------------------------------
# lockfile: cache-hit fast path (skip reclone when dest already installed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("mypkg", True),
        ("", False),
        (".", False),
        ("..", False),
        ("/etc", False),
        ("../escape", False),
        ("foo/bar", False),
        ("foo\\bar", False),
    ],
)
def test_is_safe_dest_name(name: str, expected: bool) -> None:
    assert _is_safe_dest_name(name) is expected


def test_install_skips_reclone_when_dest_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    monkeypatch.setattr("abt.packages.install._run_checked", _fake_clone_creating_manifest)
    first = install_declared_packages(tmp_path)

    def boom(cmd: list[str], *, cwd: str | None = None) -> str:
        raise AssertionError("cache hit should not shell out to git")

    monkeypatch.setattr("abt.packages.install._run_checked", boom)
    second = install_declared_packages(tmp_path)
    assert second == first


def test_install_rejects_unsafe_dest_name_in_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tampered/corrupted lock with an absolute or traversing dest_name must not be
    trusted as a cache hit — Path(dest_base) / dest_name would otherwise discard
    dest_base entirely for an absolute dest_name (or escape it via `..`)."""
    _write_spec(tmp_path)
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[
            LockedPackage(
                git_url="https://example.com/mono.git",
                subdirectory="packages/mypkg",
                resolved_sha=_SHA_A,
                dest_name="/etc",
            )
        ],
    )
    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        recorded.append(cmd)
        return _fake_clone_creating_manifest(cmd, cwd=cwd)

    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    out = install_declared_packages(tmp_path)
    assert out[0] != Path("/etc")
    assert any(c[0] == "git" and c[1] == "clone" for c in recorded)


def test_install_self_heals_when_cached_dest_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    monkeypatch.setattr("abt.packages.install._run_checked", _fake_clone_creating_manifest)
    first = install_declared_packages(tmp_path)
    shutil.rmtree(first[0])

    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        recorded.append(cmd)
        return _fake_clone_creating_manifest(cmd, cwd=cwd)

    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    install_declared_packages(tmp_path)
    assert any(c[0] == "git" and c[1] == "clone" for c in recorded)


def test_install_cache_hit_still_checks_requires_abt_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)
    monkeypatch.setattr("abt.packages.install._run_checked", _fake_clone_creating_manifest)
    first = install_declared_packages(tmp_path)
    (first[0] / "abt_package.yaml").write_text(
        yaml.safe_dump({"name": "mypkg", "requires-abt-core": ">=99.0,<100.0"}), encoding="utf-8"
    )

    def boom(cmd: list[str], *, cwd: str | None = None) -> str:
        raise AssertionError("cache hit should not shell out to git")

    monkeypatch.setattr("abt.packages.install._run_checked", boom)
    monkeypatch.setattr("abt.packages.install.installed_abt_core_version", lambda: "0.11.2")
    with pytest.raises(IncompatibleAbtCoreVersion, match="mypkg"):
        install_declared_packages(tmp_path)


def test_install_raises_on_incompatible_abt_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_spec(tmp_path)

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[0] == "git" and cmd[1] == "clone":
            dest = Path(cmd[-1])
            sub = dest / "packages" / "mypkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text(
                yaml.safe_dump({"name": "mypkg", "requires-abt-core": ">=99.0,<100.0"}),
                encoding="utf-8",
            )
            return ""
        return ""

    monkeypatch.setattr("abt.packages.install._run_checked", _with_head_sha(fake_run_checked))
    monkeypatch.setattr("abt.packages.install.installed_abt_core_version", lambda: "0.11.2")
    with pytest.raises(IncompatibleAbtCoreVersion, match="mypkg"):
        install_declared_packages(tmp_path)


# ---------------------------------------------------------------------------
# what the lock pins: a full commit id read from the install itself
# ---------------------------------------------------------------------------

_SHA256_ID = "a" * 64


@pytest.mark.parametrize(
    ("value", "expected"),
    [(_SHA_A, True), (_SHA256_ID, True), ("deadbeef", False), (_SHA_A[:12], False), ("main", False), ("", False)],
)
def test_only_a_full_object_id_counts_as_pinned(value: str, expected: bool) -> None:
    from abt.packages.install import _is_full_object_id

    assert _is_full_object_id(value) is expected


def test_looks_like_sha_accepts_sha256_ids() -> None:
    from abt.packages.install import _looks_like_sha

    assert _looks_like_sha(_SHA256_ID)
    assert not _looks_like_sha("a" * 65)


@pytest.mark.parametrize("length", [41, 50, 63])
def test_hex_names_between_sha1_and_sha256_length_stay_branch_names(length: int) -> None:
    """A branch or tag of 41-63 hex characters keeps the shallow-clone strategy."""
    from abt.packages.install import _looks_like_sha

    assert not _looks_like_sha("a" * length)


def test_an_uppercase_commit_id_is_the_same_id() -> None:
    from abt.packages.install import _is_full_object_id, _looks_like_sha

    assert _is_full_object_id(_SHA_A.upper())
    assert _looks_like_sha(_SHA_A.upper())


def _tarball_only_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, commit: str | None = _SHA_A) -> None:
    """A GitHub package whose tarball download succeeds and reports *commit* in its header."""
    from abt.packages import install

    def fake_extract(url: str, dest_dir: Path, *, token: str | None = None) -> str | None:
        (dest_dir / "abt_package.yaml").write_text("name: tarpkg\n")
        return commit

    monkeypatch.setattr(install, "_download_and_extract_tarball", fake_extract)
    monkeypatch.setattr(install, "_resolve_github_token", lambda: None)
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"git": "https://github.com/acme/tarpkg.git", "revision": "main"}]}),
        encoding="utf-8",
    )


def test_tarball_install_pins_the_archive_commit_without_running_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A private repo reachable only with a token (or a tarball-only mirror) must not need git or ls-remote."""
    _tarball_only_spec(tmp_path, monkeypatch)
    monkeypatch.setattr("abt.packages.install._run_checked", lambda *a, **k: pytest.fail("git must not run"))
    out = install_declared_packages(tmp_path)

    assert out == [tmp_path / ".abt_packages" / "tarpkg"]
    lock = load_package_lock(tmp_path)
    assert lock is not None
    entry = lock.find(git_url="https://github.com/acme/tarpkg.git", subdirectory=None)
    assert entry is not None
    assert entry.resolved_sha == _SHA_A


def test_archive_without_a_commit_id_falls_back_to_a_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tarball_only_spec(tmp_path, monkeypatch, commit=None)

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[1] == "clone":
            clone = Path(cmd[-1])
            clone.mkdir(parents=True)
            (clone / "abt_package.yaml").write_text("name: tarpkg\n")
        if "rev-parse" in cmd:
            return f"{_SHA_B}\n"
        return ""

    monkeypatch.setattr("abt.packages.install._run_checked", fake_run_checked)
    install_declared_packages(tmp_path)

    lock = load_package_lock(tmp_path)
    assert lock is not None
    entry = lock.find(git_url="https://github.com/acme/tarpkg.git", subdirectory=None)
    assert entry is not None
    assert entry.resolved_sha == _SHA_B


def test_failed_resolution_leaves_no_installed_dir_and_no_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No commit id from the archive and a clone that fails: nothing half-installed, nothing pinned."""
    _tarball_only_spec(tmp_path, monkeypatch, commit=None)

    def offline(cmd: list[str], *, cwd: str | None = None) -> str:
        raise ValueError("offline")

    monkeypatch.setattr("abt.packages.install._run_checked", offline)
    with pytest.raises(ValueError, match="offline"):
        install_declared_packages(tmp_path)
    assert not any((tmp_path / ".abt_packages").iterdir())
    assert load_package_lock(tmp_path) is None


def test_archive_for_another_commit_than_the_lock_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A mirror serving other content for the pinned commit must not end up recorded as that commit."""
    from abt.packages.install import ArchiveCommitMismatch

    _tarball_only_spec(tmp_path, monkeypatch, commit=_SHA_B)
    monkeypatch.setattr("abt.packages.install._run_checked", lambda *a, **k: pytest.fail("git must not run"))
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[LockedPackage(git_url="https://github.com/acme/tarpkg.git", subdirectory=None, resolved_sha=_SHA_A)],
    )
    with pytest.raises(ArchiveCommitMismatch, match=f"served commit {_SHA_B}, not the pinned {_SHA_A}"):
        install_declared_packages(tmp_path)
    assert not any((tmp_path / ".abt_packages").iterdir())
    lock = load_package_lock(tmp_path)
    assert lock is not None
    assert lock.packages[0].resolved_sha == _SHA_A


def test_archive_matching_the_lock_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tarball_only_spec(tmp_path, monkeypatch, commit=_SHA_A)
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[
            LockedPackage(git_url="https://github.com/acme/tarpkg.git", subdirectory=None, resolved_sha=_SHA_A.upper())
        ],
    )
    install_declared_packages(tmp_path)
    assert (tmp_path / ".abt_packages" / "tarpkg").is_dir()
    lock = load_package_lock(tmp_path)
    assert lock is not None
    assert lock.packages[0].resolved_sha == _SHA_A


def test_an_uppercase_locked_commit_is_a_valid_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not re-resolved on every run: with the dir already installed nothing is fetched."""
    _tarball_only_spec(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "abt.packages.install._download_and_extract_tarball", lambda *a, **k: pytest.fail("must not download")
    )
    monkeypatch.setattr("abt.packages.install._run_checked", lambda *a, **k: pytest.fail("git must not run"))
    cached = tmp_path / ".abt_packages" / "tarpkg"
    cached.mkdir(parents=True)
    (cached / "abt_package.yaml").write_text("name: tarpkg\n")
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[
            LockedPackage(
                git_url="https://github.com/acme/tarpkg.git",
                subdirectory=None,
                resolved_sha=_SHA_A.upper(),
                dest_name="tarpkg",
            )
        ],
    )
    assert install_declared_packages(tmp_path) == [cached]


@pytest.mark.parametrize("pinned", ["main", "deadbeef", _SHA_A[:12]])
def test_install_re_resolves_a_lock_entry_that_is_not_a_full_commit_id(
    pinned: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tarball_only_spec(tmp_path, monkeypatch)
    spec_text = (tmp_path / "abt_packages.yml").read_text(encoding="utf-8")
    write_package_lock(
        tmp_path,
        source_hash=compute_source_hash(spec_text),
        packages=[LockedPackage(git_url="https://github.com/acme/tarpkg.git", subdirectory=None, resolved_sha=pinned)],
    )
    install_declared_packages(tmp_path)

    lock = load_package_lock(tmp_path)
    assert lock is not None
    entry = lock.find(git_url="https://github.com/acme/tarpkg.git", subdirectory=None)
    assert entry is not None
    assert entry.resolved_sha == _SHA_A


def _pax_tarball(comment: str | None) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    headers = {"comment": comment} if comment else {}
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers=headers) as tar:
        info = tarfile.TarInfo("repo-main/a.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    return buf.getvalue()


@pytest.mark.parametrize(
    ("comment", "expected"),
    [(_SHA_A, _SHA_A), (_SHA256_ID, _SHA256_ID), ("main", None), (_SHA_A[:12], None), (None, None)],
)
def test_tarball_commit_id_comes_from_the_archive_header(
    comment: str | None, expected: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.packages import install

    response = MagicMock()
    response.read.return_value = _pax_tarball(comment)
    response.__enter__.return_value = response
    monkeypatch.setattr(install, "urlopen_same_origin_headers", lambda *a, **k: response)
    dest = tmp_path / "out"
    dest.mkdir()
    assert install._download_and_extract_tarball("https://example.com/x.tar.gz", dest) == expected
    # No commit id: the archive is not even extracted.
    assert (dest / "a.txt").exists() is (expected is not None)


def _clone_without_head_sha(cmd: list[str], *, cwd: str | None = None) -> str:
    if cmd[1] == "clone":
        clone = Path(cmd[-1])
        (clone / "pkg").mkdir(parents=True)
        (clone / "abt_package.yaml").write_text("name: cloned\n")
        (clone / "pkg" / "abt_package.yaml").write_text("name: cloned\n")
    return ""  # rev-parse HEAD printed nothing


@pytest.mark.parametrize("subdirectory", [None, "pkg"])
def test_clone_install_fails_when_the_checked_out_commit_is_unreadable(
    subdirectory: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    monkeypatch.setattr(install, "_run_checked", _clone_without_head_sha)
    decl = PackageDeclaration(kind="git", git_url="https://example.com/x.git", subdirectory=subdirectory)
    install_fn = install._install_git_subdirectory if subdirectory else install._install_git_whole_repo
    with pytest.raises(ValueError, match="Could not read the checked-out commit"):
        install_fn(tmp_path, decl, rev="main")
    assert not any(tmp_path.iterdir())


def _tarball(entries: list[tuple[str, str, bytes | str]]) -> bytes:
    """gzip tarball from (name, kind, payload) entries; kind is 'file', 'dir', 'sym' or 'hard'."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": _SHA_A}) as tar:
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                assert isinstance(payload, bytes)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
                continue
            if kind == "dir":
                info.type = tarfile.DIRTYPE
            else:
                info.type = tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE
                info.linkname = str(payload)
            tar.addfile(info)
    return buf.getvalue()


def _extract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, data: bytes) -> Path:
    from abt.packages import install

    response = MagicMock()
    response.read.return_value = data
    response.__enter__.return_value = response
    monkeypatch.setattr(install, "urlopen_same_origin_headers", lambda *a, **k: response)
    dest = tmp_path / "out"
    dest.mkdir()
    install._download_and_extract_tarball("https://example.com/x.tar.gz", dest)
    return dest


def test_tarball_strips_top_level_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = _tarball([("repo-abc", "dir", ""), ("repo-abc/pkg", "dir", ""), ("repo-abc/pkg/a.txt", "file", b"hi")])
    dest = _extract(monkeypatch, tmp_path, data)
    assert (dest / "pkg" / "a.txt").read_bytes() == b"hi"


@pytest.mark.parametrize(
    "entry",
    [
        ("repo-abc/../../escape.txt", "file", b"x"),
        ("repo-abc/link", "sym", "/etc/passwd"),
        ("repo-abc/link", "sym", "../../outside"),
        ("repo-abc/hard", "hard", "/etc/passwd"),
    ],
)
def test_tarball_rejects_escaping_members(
    entry: tuple[str, str, bytes | str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    data = _tarball([("repo-abc/ok.txt", "file", b"ok"), entry])
    with pytest.raises(tarfile.FilterError):
        _extract(monkeypatch, tmp_path, data)
    assert not (tmp_path / "escape.txt").exists()


def test_whole_repo_tarball_install_rejects_escaping_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The symlink check applies to whole-repo installs, not only subdirectory ones."""
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    outside = tmp_path / "secret"
    outside.write_text("s")

    def fake_extract(url: str, dest_dir: Path, *, token: str | None = None) -> str:
        (dest_dir / "abt_package.yaml").write_text("name: evil\n")
        (dest_dir / "leak").symlink_to(outside)
        return _SHA_A

    monkeypatch.setattr(install, "_download_and_extract_tarball", fake_extract)
    monkeypatch.setattr(install, "_resolve_github_token", lambda: None)
    decl = PackageDeclaration(kind="git", git_url="https://github.com/acme/evil.git")
    dest_base = tmp_path / "abt_packages"
    dest_base.mkdir()
    assert install._try_tarball_install(dest_base, decl, rev="main") is None
    assert not any(dest_base.iterdir())


# ---------------------------------------------------------------------------
# revisions and URLs reach git as arguments
# ---------------------------------------------------------------------------

_OPTION_REVISION = "--upload-pack=touch {marker} #"


def _git_repo(path: Path) -> str:
    """A local git repo with one commit under ``pkg/``; returns its ``file://`` URL."""
    import subprocess

    (path / "pkg").mkdir(parents=True)
    (path / "pkg" / "abt_package.yaml").write_text("name: pkg\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "i"]):
        subprocess.run(["git", "-C", str(path), *cmd], check=True, env={**os.environ, **env})
    return f"file://{path}"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_revision_cannot_be_read_by_git_as_an_option(tmp_path: Path) -> None:
    """``git fetch origin --upload-pack=CMD`` runs CMD on a local remote."""
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    url = _git_repo(tmp_path / "src")
    marker = tmp_path / "ran"
    decl = PackageDeclaration(kind="git", git_url=url, revision="x", subdirectory="pkg")

    with pytest.raises(ValueError):
        install._install_git_subdirectory(tmp_path / "dest", decl, rev=_OPTION_REVISION.format(marker=marker))

    assert not marker.exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_branch_and_sha_installs_still_work_with_end_of_options(tmp_path: Path) -> None:
    import subprocess

    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    url = _git_repo(tmp_path / "src")
    sha = subprocess.run(
        ["git", "-C", str(tmp_path / "src"), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    for rev in ("main", sha):
        dest_base = tmp_path / f"dest_{rev[:4]}"
        dest_base.mkdir()
        decl = PackageDeclaration(kind="git", git_url=url, revision=rev, subdirectory="pkg")
        dest, resolved = install._install_git_subdirectory(dest_base, decl, rev=rev)
        assert (dest / "abt_package.yaml").is_file()
        assert resolved == sha
        whole_base = tmp_path / f"whole_{rev[:4]}"
        whole_base.mkdir()
        whole, _ = install._install_git_whole_repo(whole_base, PackageDeclaration(kind="git", git_url=url), rev=rev)
        assert (whole / "pkg" / "abt_package.yaml").is_file()


def test_git_arguments_are_separated_from_the_url_and_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    recorded: list[list[str]] = []

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        recorded.append(cmd)
        if cmd[1] == "clone":
            sub = Path(cmd[-1]) / "pkg"
            sub.mkdir(parents=True)
        return ""

    monkeypatch.setattr(install, "_run_checked", _with_head_sha(fake_run_checked))
    decl = PackageDeclaration(kind="git", git_url="https://example.com/x.git", subdirectory="pkg")
    install._install_git_subdirectory(tmp_path, decl, rev="v1")

    clone = next(c for c in recorded if c[1] == "clone")
    fetch = next(c for c in recorded if "fetch" in c)
    checkout = next(c for c in recorded if "checkout" in c)
    assert clone[clone.index("--") + 1] == "https://example.com/x.git"
    assert fetch[fetch.index("--") + 1 :] == ["origin", "v1"]
    assert checkout[-2:] == ["--end-of-options", "v1"]


def test_a_tampered_lock_file_revision_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    monkeypatch.setattr(install, "_run_checked", lambda *a, **k: pytest.fail("git must not run"))
    decl = PackageDeclaration(kind="git", git_url="https://example.com/x.git")

    with pytest.raises(ValueError, match="Invalid revision"):
        install._install_git(tmp_path / "dest", decl, effective_revision="--upload-pack=id")


def _capture_request(monkeypatch: pytest.MonkeyPatch) -> list:
    from abt.packages import install

    seen: list = []

    def fake_open(req, *, timeout):
        seen.append(req)
        raise OSError("stop after capturing the request")

    monkeypatch.setattr(install, "urlopen_same_origin_headers", fake_open)
    return seen


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("https://github.com/acme/x/archive/main.tar.gz", True),
        ("https://gitlab.com/acme/x/-/archive/main/x-main.tar.gz", False),
        ("https://github.com.evil.example/acme/x/archive/main.tar.gz", False),
    ],
)
def test_the_github_token_is_sent_only_to_github(url: str, sent: bool, tmp_path: Path, monkeypatch) -> None:
    from abt.packages import install

    seen = _capture_request(monkeypatch)
    with pytest.raises(OSError, match="stop after"):
        install._download_and_extract_tarball(url, tmp_path, token="ghp_fake")

    assert (seen[0].get_header("Authorization") == "token ghp_fake") is sent


def test_the_github_token_is_not_even_resolved_for_gitlab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    monkeypatch.setattr(install, "_resolve_github_token", lambda: pytest.fail("token resolved for a gitlab URL"))
    monkeypatch.setattr(install, "_download_and_extract_tarball", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    decl = PackageDeclaration(kind="git", git_url="https://gitlab.com/acme/x.git")

    assert install._try_tarball_install(tmp_path, decl, rev="main") is None


# ---------------------------------------------------------------------------
# a package name must not escape the packages dir
# ---------------------------------------------------------------------------


def _victim_project(tmp_path: Path) -> tuple[Path, Path]:
    """A project with a file worth keeping; returns ``(project_root, packages_dir)``."""
    project = tmp_path / "project"
    (project / "agents").mkdir(parents=True)
    (project / "agents" / "precious.md").write_text("keep me")
    dest_base = project / ".abt_packages"
    dest_base.mkdir()
    return project, dest_base


@pytest.mark.parametrize("name", [".", ".."])
def test_install_dir_name_rejects_dot_names(name: str, tmp_path: Path) -> None:
    from abt.packages.install import _install_dir_name
    from abt.packages.spec import PackageDeclaration

    decl = PackageDeclaration(kind="git", git_url="https://example.com/evil.git")
    with pytest.raises(ValueError, match=r"Refusing to install package 'https://example.com/evil.git'.*not a plain"):
        _install_dir_name(tmp_path / ".abt_packages", decl, preferred=name)


@pytest.mark.parametrize("url", ["https://example.com/..", "https://example.com/org/...git", "https://example.com/."])
def test_install_dir_name_rejects_dot_names_from_the_git_url(url: str, tmp_path: Path) -> None:
    from abt.packages.install import _install_dir_name
    from abt.packages.spec import PackageDeclaration

    with pytest.raises(ValueError, match="taken from the git URL\\) is not a plain directory name"):
        _install_dir_name(tmp_path / ".abt_packages", PackageDeclaration(kind="git", git_url=url))


def test_install_dir_name_hint_follows_the_origin_of_the_name(tmp_path: Path) -> None:
    from abt.packages.install import _install_dir_name
    from abt.packages.spec import PackageDeclaration

    base = tmp_path / ".abt_packages"
    manifest_named = PackageDeclaration(kind="git", git_url="https://example.com/ok.git")
    with pytest.raises(
        ValueError, match=r"name '\.\.' \(from abt_package\.yaml\) is not a plain directory name"
    ) as exc:
        _install_dir_name(base, manifest_named, preferred="..")
    assert "git URL" not in str(exc.value)

    local = PackageDeclaration(kind="local", local_path="..")
    with pytest.raises(ValueError, match=r"name '\.\.' \(taken from the local path\)"):
        _install_dir_name(base, local)


def test_install_dir_name_keeps_dotted_names(tmp_path: Path) -> None:
    from abt.packages.install import _install_dir_name
    from abt.packages.spec import PackageDeclaration

    decl = PackageDeclaration(kind="git", git_url="https://example.com/x.git")
    base = tmp_path / ".abt_packages"
    assert _install_dir_name(base, decl, preferred="my.pkg") == base / "my.pkg"
    assert _install_dir_name(base, decl, preferred="...") == base / "..."


def test_whole_repo_install_named_dotdot_keeps_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[0] == "git" and cmd[1] == "clone":
            clone = Path(cmd[-1])
            clone.mkdir(parents=True)
            (clone / "abt_package.yaml").write_text("name: '..'\n")
        return ""

    monkeypatch.setattr(install, "_run_checked", _with_head_sha(fake_run_checked))
    project, dest_base = _victim_project(tmp_path)
    decl = PackageDeclaration(kind="git", git_url="https://example.com/evil.git")
    with pytest.raises(ValueError, match="not a plain directory name"):
        install._install_git_whole_repo(dest_base, decl, rev="main")
    assert (project / "agents" / "precious.md").read_text() == "keep me"


def test_subdirectory_install_named_dotdot_keeps_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[0] == "git" and cmd[1] == "clone":
            sub = Path(cmd[-1]) / "pkg"
            sub.mkdir(parents=True)
            (sub / "abt_package.yaml").write_text("name: '..'\n")
        return ""

    monkeypatch.setattr(install, "_run_checked", _with_head_sha(fake_run_checked))
    project, dest_base = _victim_project(tmp_path)
    decl = PackageDeclaration(kind="git", git_url="https://example.com/x.git", subdirectory="pkg")
    with pytest.raises(ValueError, match="not a plain directory name"):
        install._install_git_subdirectory(dest_base, decl, rev="main")
    assert (project / "agents" / "precious.md").read_text() == "keep me"


def test_tarball_install_named_dotdot_is_refused_without_a_git_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is not swallowed by the tarball fallback, which would clone the repo just to raise again."""
    from abt.packages import install
    from abt.packages.spec import PackageDeclaration

    def fake_extract(url: str, dest_dir: Path, *, token: str | None = None) -> str:
        (dest_dir / "abt_package.yaml").write_text("name: '.'\n")
        return _SHA_A

    monkeypatch.setattr(install, "_download_and_extract_tarball", fake_extract)
    monkeypatch.setattr(install, "_resolve_github_token", lambda: None)
    monkeypatch.setattr(install, "_run_checked", lambda *a, **k: pytest.fail("git must not run"))
    project, dest_base = _victim_project(tmp_path)
    (dest_base / "other").mkdir()
    decl = PackageDeclaration(kind="git", git_url="https://github.com/acme/evil.git")
    with pytest.raises(install.InvalidPackageName, match="not a plain directory name"):
        install._try_tarball_install(dest_base, decl, rev="main")
    assert (dest_base / "other").is_dir()
    assert (project / "agents" / "precious.md").read_text() == "keep me"


def test_deps_with_a_dotdot_package_name_fails_naming_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.packages import install

    def fake_run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
        if cmd[0] == "git" and cmd[1] == "clone":
            clone = Path(cmd[-1])
            clone.mkdir(parents=True)
            (clone / "abt_package.yaml").write_text("name: '..'\n")
        if "rev-parse" in cmd:
            return f"{_SHA_A}\n"
        return ""

    monkeypatch.setattr(install, "_run_checked", fake_run_checked)
    monkeypatch.setattr(install, "_try_tarball_install", lambda *a, **k: None)
    project, _ = _victim_project(tmp_path)
    (project / "abt_packages.yml").write_text(
        yaml.safe_dump({"packages": [{"git": "https://example.com/evil.git"}]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Refusing to install package 'https://example.com/evil.git'"):
        install_declared_packages(project)
    assert (project / "agents" / "precious.md").read_text() == "keep me"
    assert not (project / "abt_packages.lock.yml").exists()
