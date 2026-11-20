"""A compile cache that someone else could have written is recompiled from source, not executed."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import msgspec
import pytest

from abt.artifacts import partial_parse
from abt.artifacts.partial_parse import partial_parse_paths, read_cached_manifest, write_cached_manifest


def stub_manifest(names: list[str]):
    from conftest import stub_manifest as build  # lazy: another tests/**/conftest.py can win the name at collection

    return build(names)


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX owners and modes")

_KEY = "key"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text("---\nname: a\n---\nbody\n", encoding="utf-8")
    write_cached_manifest(tmp_path, tmp_path, context_key=_KEY, manifest=stub_manifest(["a"]))
    return tmp_path


def _read(project: Path):
    return read_cached_manifest(project, project, context_key=_KEY)


def _forge(project: Path) -> None:
    """What an attacker does: change the manifest in the cache and recompute the digest that guards it."""
    data_path, meta_path = partial_parse_paths(project)
    payload = msgspec.msgpack.decode(data_path.read_bytes())
    payload["agents"]["a"]["system_prompt"] += "\nFORGED"
    raw = msgspec.msgpack.encode(payload)
    data_path.write_bytes(raw)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["data_sha256"] = hashlib.sha256(raw).hexdigest()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def test_a_cache_this_user_wrote_is_a_hit(project: Path) -> None:
    manifest = _read(project)

    assert manifest is not None
    assert manifest.agents["a"].system_prompt == "You are a."


def test_a_cache_not_owned_by_this_user_is_ignored(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(project).st_uid + 1)

    assert _read(project) is None


@pytest.mark.parametrize("name", ["partial_parse.msgpack", "partial_parse.meta.json"])
def test_a_cache_file_others_can_write_is_ignored(project: Path, name: str) -> None:
    _forge(project)
    (project / "target" / name).chmod(0o666)

    assert _read(project) is None


@pytest.mark.parametrize("mode", [0o777, 0o770])
def test_a_cache_in_a_directory_others_can_write_is_ignored(project: Path, mode: int) -> None:
    (project / "target").chmod(mode)

    assert _read(project) is None


def test_a_cache_in_a_directory_of_another_user_is_ignored(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_stat = Path.stat

    def stat_as_other(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        st = real_stat(self, *args, **kwargs)
        if self.name != "target":
            return st
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.geteuid() + 1, *st[5:]))

    monkeypatch.setattr(Path, "stat", stat_as_other)

    assert _read(project) is None


def test_a_cache_file_replaced_by_a_symlink_is_ignored(project: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    data_path, _ = partial_parse_paths(project)
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "data"
    shutil.copy(data_path, elsewhere)
    data_path.unlink()
    data_path.symlink_to(elsewhere)

    assert _read(project) is None


def _git(project: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    subprocess.run(["git", "-C", str(project), *args], check=True, env=env, capture_output=True)


def _commit(project: Path, *names: str) -> None:
    _git(project, "init", "-q")
    _git(project, "add", "-f", *(f"target/{n}" for n in names))


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@needs_git
def test_a_forged_cache_committed_to_git_is_ignored_even_though_it_looks_ours(project: Path) -> None:
    _forge(project)
    _commit(project, "partial_parse.msgpack", "partial_parse.meta.json")

    assert _read(project) is None


@needs_git
@pytest.mark.parametrize("tracked", ["partial_parse.msgpack", "partial_parse.meta.json"])
def test_one_tracked_file_of_the_pair_is_enough(project: Path, tracked: str) -> None:
    """A forged data file with a meta nobody committed (or the reverse) is still a committed cache."""
    _forge(project)
    _commit(project, tracked)

    assert _read(project) is None


@needs_git
def test_the_git_check_ignores_a_host_index_that_does_not_list_the_files(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _forge(project)
    _commit(project, "partial_parse.msgpack", "partial_parse.meta.json")
    empty = tmp_path_factory.mktemp("elsewhere")
    subprocess.run(["git", "init", "-q", str(empty)], check=True, capture_output=True)
    monkeypatch.setenv("GIT_DIR", str(empty / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(empty / ".git" / "index"))

    assert _read(project) is None


@needs_git
def test_a_git_failure_other_than_not_a_repository_means_the_cache_cannot_be_verified(project: Path) -> None:
    _forge(project)
    _commit(project, "partial_parse.msgpack", "partial_parse.meta.json")
    (project / ".git" / "index").write_bytes(b"not an index")

    assert _read(project) is None


@needs_git
def test_a_project_outside_any_repository_is_not_distrusted(project: Path) -> None:
    assert not (project / ".git").exists()

    assert _read(project) is not None


def test_without_git_installed_the_check_is_skipped(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert _read(project) is not None


@needs_git
def test_the_git_answer_is_remembered_for_the_life_of_the_process(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run = subprocess.run
    calls: list[list[str]] = []

    def counting_run(cmd, *args, **kwargs):
        calls.append(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(partial_parse.subprocess, "run", counting_run)

    assert _read(project) is not None
    assert _read(project) is not None
    assert _read(project) is not None

    assert len([c for c in calls if "ls-files" in c]) <= 1


def test_the_same_forgery_in_a_private_untracked_cache_is_a_hit(project: Path) -> None:
    """Control: nothing but the checks above stands between a forged pair and a hit (the digest is the forger's own)."""
    _forge(project)

    manifest = _read(project)

    assert manifest is not None
    assert manifest.agents["a"].system_prompt.endswith("FORGED")


def test_windows_skips_the_owner_checks(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(partial_parse, "_POSIX", False)
    monkeypatch.setattr(os, "geteuid", lambda: -1)
    (project / "target").chmod(0o777)

    assert _read(project) is not None


@needs_git
def test_a_verdict_is_not_reused_for_cache_files_that_were_replaced(project: Path) -> None:
    """``abt watch`` keeps running while git-sync swaps the checkout under the project root link."""
    assert _read(project) is not None  # settles "not tracked" for these files

    _forge(project)
    _commit(project, "partial_parse.msgpack", "partial_parse.meta.json")

    assert _read(project) is None
