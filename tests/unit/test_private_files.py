"""Files that can hold secrets are created owner-only (0600) in owner-only directories (0700)."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from abt.artifacts import write_manifest
from abt.artifacts.compiled_writer import write_compiled_files
from abt.artifacts.context_workflow import materialize_context_from_manifest
from abt.artifacts.models import ContextResource
from abt.commands.init import InitOptions, init_project
from abt.commands.init_templates import INIT_TEMPLATE_BASIC
from abt.infra import cli_logging
from abt.infra.approvals.store import SqliteApprovalStore
from abt.infra.cli_logging import cli_file_log_capture
from abt.infra.io import private_files
from abt.infra.io.workspace import _ensure_run_results_writable
from abt.project.artifacts import reset_artifacts_dir


def stub_manifest(names: list[str]):
    from conftest import stub_manifest as build  # lazy: another tests/**/conftest.py can win the name at collection

    return build(names)


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX modes")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def _umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_init_writes_the_credentials_file_owner_only(tmp_path: Path) -> None:
    options = InitOptions(
        project_name="p",
        profile_key="p",
        provider="anthropic",
        with_tests=False,
        force=False,
        template=INIT_TEMPLATE_BASIC,
        provider_params={},
    )
    init_project(tmp_path, options)

    assert _mode(tmp_path / "profiles.yaml") == 0o600
    assert _mode(tmp_path / "abt.yaml") == 0o644  # only the credentials file is tightened


def test_init_force_closes_an_existing_credentials_file(tmp_path: Path) -> None:
    (tmp_path / "profiles.yaml").write_text("old", encoding="utf-8")
    (tmp_path / "profiles.yaml").chmod(0o644)
    options = InitOptions(
        project_name="p",
        profile_key="p",
        provider="anthropic",
        with_tests=False,
        force=True,
        template=INIT_TEMPLATE_BASIC,
        provider_params={},
    )
    init_project(tmp_path, options)

    assert _mode(tmp_path / "profiles.yaml") == 0o600


def test_manifest_and_its_directory_are_owner_only(tmp_path: Path) -> None:
    write_manifest(stub_manifest(["a"]), tmp_path / "target" / "manifest.json")

    assert _mode(tmp_path / "target" / "manifest.json") == 0o600
    assert _mode(tmp_path / "target") == 0o700


def test_a_world_readable_target_dir_is_closed(tmp_path: Path) -> None:
    (tmp_path / "target").mkdir()
    (tmp_path / "target").chmod(0o755)

    write_manifest(stub_manifest(["a"]), tmp_path / "target" / "manifest.json")

    assert _mode(tmp_path / "target") == 0o700


def test_context_files_are_owner_only(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    manifest.contexts = [ContextResource(name="n", provider="local", source="context/n.md", content="fetched body")]

    materialize_context_from_manifest(manifest, tmp_path)

    context = tmp_path / "target" / "context"
    assert _mode(context) == 0o700
    assert _mode(context / "local") == 0o700
    assert _mode(context / "local" / "n.md") == 0o600


def test_log_file_and_its_rotated_copies_are_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_logging, "_LOG_MAX_BYTES", 400)
    monkeypatch.setattr(cli_logging, "_LOG_BACKUP_COUNT", 2)

    with cli_file_log_capture(tmp_path, abt_logger_only=True):
        for i in range(60):
            logging.getLogger("abt.test").warning("line %02d %s", i, "x" * 40)

    logs = tmp_path / "logs"
    assert _mode(logs) == 0o700
    names = sorted(p.name for p in logs.iterdir())
    assert "abt.log.1" in names  # rotation happened
    assert {_mode(logs / n) for n in names} == {0o600}


def test_approval_database_is_owner_only(tmp_path: Path) -> None:
    store = SqliteApprovalStore(tmp_path / "target" / "approvals" / "approvals.sqlite")
    store._ensure_conn()
    store.close()

    assert _mode(tmp_path / "target" / "approvals" / "approvals.sqlite") == 0o600


def test_run_results_dir_closes_the_target_dir(tmp_path: Path) -> None:
    _ensure_run_results_writable(tmp_path / "target" / "run_results")

    assert _mode(tmp_path / "target") == 0o700
    assert _mode(tmp_path / "target" / "run_results") == 0o700


def test_clean_recreates_target_owner_only(tmp_path: Path) -> None:
    reset_artifacts_dir(tmp_path)

    assert _mode(tmp_path / "target") == 0o700


def test_an_existing_file_keeps_its_content_when_closed(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_text("kept", encoding="utf-8")
    path.chmod(0o644)

    private_files.create_private_file(path)

    assert path.read_text(encoding="utf-8") == "kept"
    assert _mode(path) == 0o600


def test_a_symlinked_file_is_followed_to_the_file_it_names(tmp_path: Path) -> None:
    """A checkpoint database or log pointed at persistent storage keeps working."""
    real = tmp_path / "volume" / "checkpoints.sqlite"
    real.parent.mkdir()
    real.write_text("data", encoding="utf-8")
    real.chmod(0o644)
    link = tmp_path / "target" / "checkpoints.sqlite"
    link.parent.mkdir()
    link.symlink_to(real)

    private_files.create_private_file(link)

    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == "data"
    assert _mode(real) == 0o600


def test_a_dangling_symlink_creates_its_target(tmp_path: Path) -> None:
    real = tmp_path / "volume" / "abt.log"
    real.parent.mkdir()
    link = tmp_path / "abt.log"
    link.symlink_to(real)

    private_files.create_private_file(link)

    assert _mode(real) == 0o600


def test_a_dangling_symlink_into_a_world_writable_directory_is_refused(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    link = tmp_path / "abt.log"
    link.symlink_to(shared / "planted")

    with pytest.raises(OSError, match="dangling symlink"):
        private_files.create_private_file(link)

    assert not (shared / "planted").exists()


def test_a_symlinked_log_file_still_logs(tmp_path: Path) -> None:
    real = tmp_path / "volume" / "abt.log"
    real.parent.mkdir()
    real.touch()
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "abt.log").symlink_to(real)

    with cli_file_log_capture(tmp_path, abt_logger_only=True):
        logging.getLogger("abt.test").warning("kept on the volume")

    assert "kept on the volume" in real.read_text(encoding="utf-8")


def test_a_filesystem_that_refuses_chmod_does_not_break_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vfat, exFAT, CIFS, FUSE and WSL mounts answer EPERM or ENOTSUP; the log or database must still work."""

    def refuse(*_args: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", refuse)
    monkeypatch.setattr(Path, "chmod", lambda *a, **k: refuse())

    private_files.create_private_file(tmp_path / "f")
    private_files.write_private_text(tmp_path / "g", "text")
    private_files.ensure_private_dir(tmp_path / "d")
    with cli_file_log_capture(tmp_path, abt_logger_only=True):
        logging.getLogger("abt.test").warning("still logged")

    assert (tmp_path / "g").read_text(encoding="utf-8") == "text"
    assert "still logged" in (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")


def test_compiled_files_are_owner_only(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])

    counts = write_compiled_files(manifest, tmp_path)

    root = tmp_path / "target" / "compiled" / manifest.metadata.project_name
    assert counts["agents"] == 1
    assert _mode(root) == 0o700
    assert {_mode(p) for p in root.rglob("*") if p.is_file()} == {0o600}
    assert {_mode(p) for p in root.rglob("*") if p.is_dir()} == {0o700}


def test_compiled_files_are_owner_only_even_in_a_target_dir_that_is_not_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ensure_private_dir`` leaves a directory owned by someone else alone; the files must not depend on it."""
    (tmp_path / "target").mkdir()
    (tmp_path / "target").chmod(0o755)
    real_geteuid = os.geteuid
    manifest = stub_manifest(["a"])

    with monkeypatch.context() as other_user:
        other_user.setattr(private_files.os, "geteuid", lambda: real_geteuid() + 1)
        private_files.ensure_private_dir(tmp_path / "target")
    write_compiled_files(manifest, tmp_path)

    assert _mode(tmp_path / "target") == 0o755  # not ours: untouched
    root = tmp_path / "target" / "compiled" / manifest.metadata.project_name
    assert {_mode(p) for p in root.rglob("*") if p.is_file()} == {0o600}


def test_on_windows_nothing_is_chmodded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(private_files, "_POSIX", False)
    calls: list[object] = []
    monkeypatch.setattr(os, "fchmod", lambda *a: calls.append(a), raising=False)
    monkeypatch.setattr(Path, "chmod", lambda *a, **k: calls.append(a))

    private_files.ensure_private_dir(tmp_path / "d")
    private_files.create_private_file(tmp_path / "f")

    assert calls == []


def test_an_older_world_readable_compile_cache_is_closed_when_rewritten(tmp_path: Path) -> None:
    from abt.artifacts.partial_parse import partial_parse_paths, write_cached_manifest

    data_path, meta_path = partial_parse_paths(tmp_path)
    data_path.parent.mkdir()
    for path in (data_path, meta_path):
        path.write_text("old", encoding="utf-8")
        path.chmod(0o644)

    write_cached_manifest(tmp_path, tmp_path, context_key="k", manifest=stub_manifest(["a"]))

    assert (_mode(data_path), _mode(meta_path)) == (0o600, 0o600)


def test_the_first_context_write_creates_target_owner_only(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    manifest.contexts = [ContextResource(name="n", provider="local", source="context/n.md", content="fetched body")]

    materialize_context_from_manifest(manifest, tmp_path)

    assert _mode(tmp_path / "target") == 0o700


def test_the_first_compiled_write_creates_the_compiled_dir_owner_only(tmp_path: Path) -> None:
    write_compiled_files(stub_manifest(["a"]), tmp_path)

    assert _mode(tmp_path / "target" / "compiled") == 0o700


def test_a_file_owned_by_another_user_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "planted"
    path.write_text("theirs", encoding="utf-8")
    real_geteuid = os.geteuid
    monkeypatch.setattr(private_files.os, "geteuid", lambda: real_geteuid() + 1)

    with pytest.raises(PermissionError, match="owned by another user"):
        private_files.write_private_text(path, "secret")
    with pytest.raises(PermissionError, match="owned by another user"):
        private_files.create_private_file(path)

    assert path.read_text(encoding="utf-8") == "theirs"  # refused before anything was truncated or written


def test_root_may_use_a_file_that_belongs_to_the_host_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bind-mounted project is the host user's, and abt runs as root in the container."""
    path = tmp_path / "f"
    path.write_text("kept", encoding="utf-8")
    path.chmod(0o644)
    monkeypatch.setattr(private_files.os, "geteuid", lambda: 0)

    private_files.create_private_file(path)

    assert path.read_text(encoding="utf-8") == "kept"


def test_the_text_goes_to_the_file_that_was_checked_not_to_whatever_the_name_points_at_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "profiles.yaml"
    decoy = tmp_path / "decoy"
    decoy.write_text("untouched", encoding="utf-8")
    real_fchmod = os.fchmod

    def swap_in_a_symlink(fd: int, mode: int) -> None:
        real_fchmod(fd, mode)
        path.rename(tmp_path / "checked")
        path.symlink_to(decoy)

    monkeypatch.setattr(private_files.os, "fchmod", swap_in_a_symlink)

    private_files.write_private_text(path, "secret")

    assert decoy.read_text(encoding="utf-8") == "untouched"
    assert (tmp_path / "checked").read_text(encoding="utf-8") == "secret"


@pytest.mark.parametrize("journal_mode", ["WAL", "DELETE"])
def test_sqlite_sidecars_get_the_mode_of_the_private_database(tmp_path: Path, journal_mode: str) -> None:
    """The ``-wal``, ``-shm`` and ``-journal`` files copy the main file's permissions, so closing it is enough."""
    db = tmp_path / "checkpoints.sqlite"
    private_files.create_private_file(db)
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        conn.execute("CREATE TABLE t (x)")
        conn.execute("BEGIN")
        conn.execute("INSERT INTO t VALUES (1)")
        seen = {p.name: _mode(p) for p in tmp_path.iterdir()}  # mid-transaction, while the sidecars exist
        conn.execute("COMMIT")
    finally:
        conn.close()

    assert len(seen) > 1
    assert set(seen.values()) == {0o600}


def test_a_compile_cache_in_a_new_directory_is_reused_under_a_group_writable_umask(tmp_path: Path) -> None:
    from abt.artifacts.partial_parse import read_cached_manifest, write_cached_manifest

    old = os.umask(0o002)
    try:
        write_cached_manifest(tmp_path, tmp_path, context_key="k", manifest=stub_manifest(["a"]))
    finally:
        os.umask(old)

    assert _mode(tmp_path / "target") == 0o700
    assert read_cached_manifest(tmp_path, tmp_path, context_key="k") is not None
