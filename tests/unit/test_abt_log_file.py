"""``logs/abt.log`` is appended to and rotated, never truncated by the next command."""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

from abt.infra import cli_logging
from abt.infra.cli_logging import cli_file_log_capture


def _log(message: str, tmp_path: Path) -> None:
    with cli_file_log_capture(tmp_path, abt_logger_only=True):
        logging.getLogger("abt.test").warning(message)


def test_a_later_command_appends_instead_of_truncating_the_log(tmp_path: Path) -> None:
    _log("service crash detail", tmp_path)
    _log("other command", tmp_path)

    text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "service crash detail" in text
    assert "other command" in text


def test_log_rotates_by_size_and_keeps_a_bounded_number_of_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_logging, "_LOG_MAX_BYTES", 400)
    monkeypatch.setattr(cli_logging, "_LOG_BACKUP_COUNT", 2)

    with cli_file_log_capture(tmp_path, abt_logger_only=True):
        for i in range(60):
            logging.getLogger("abt.test").warning("line %02d %s", i, "x" * 40)

    names = sorted(p.name for p in (tmp_path / "logs").iterdir())
    assert names == ["abt.log", "abt.log.1", "abt.log.2"]
    assert "line 59" in (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")


def test_a_process_follows_another_process_rotating_the_shared_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_logging, "_LOG_MAX_BYTES", 300)
    path = tmp_path / "abt.log"
    service = cli_logging.open_log_file_handler(path)
    command = cli_logging.open_log_file_handler(path)  # a second process holds its own descriptor

    def emit(handler: logging.Handler, message: str) -> None:
        handler.handle(logging.LogRecord("abt.test", logging.WARNING, __file__, 1, message, None, None))

    try:
        for i in range(8):
            emit(command, f"command {i} " + "x" * 40)  # this one rotates
        emit(service, "service after rotation")
        emit(command, "command after rotation")
    finally:
        service.close()
        command.close()

    current = path.read_text(encoding="utf-8")
    assert "service after rotation" in current
    assert "command after rotation" in current
    assert "service after rotation" not in (tmp_path / "abt.log.1").read_text(encoding="utf-8")


def test_a_log_directory_removed_under_a_running_process_does_not_raise_into_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging, "raiseExceptions", False)  # a failed write is reported, never raised
    logs = tmp_path / "logs"
    logs.mkdir()
    handler = cli_logging.open_log_file_handler(logs / "abt.log")

    def emit(message: str) -> None:
        handler.handle(logging.LogRecord("abt.test", logging.WARNING, __file__, 1, message, None, None))

    try:
        emit("before")
        (logs / "abt.log").unlink()
        logs.rmdir()
        emit("while the directory is gone")  # must not raise
        logs.mkdir(exist_ok=True)  # the handler has already recreated it
        emit("after")
    finally:
        handler.close()

    assert "after" in (logs / "abt.log").read_text(encoding="utf-8")


def test_a_workspace_that_is_gone_is_reported_not_recreated_by_a_late_record(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    logs = workspace / "logs"
    logs.mkdir(parents=True)
    handler = cli_logging.open_log_file_handler(logs / "abt.log")
    failures: list[logging.LogRecord] = []
    handler.handleError = failures.append  # type: ignore[method-assign]

    try:
        shutil.rmtree(workspace)
        handler.handle(logging.LogRecord("abt.test", logging.WARNING, __file__, 1, "late record", None, None))
    finally:
        handler.close()

    assert len(failures) == 1
    assert not workspace.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
def test_the_log_follows_a_project_root_symlink_repointed_to_a_checkout_without_logs_dir(tmp_path: Path) -> None:
    """git-sync repoints the root to a fresh checkout, which lacks the git-ignored ``logs/``."""
    first, second, root = tmp_path / "first", tmp_path / "second", tmp_path / "repo"
    first.mkdir()
    second.mkdir()
    root.symlink_to(first)
    failures: list[logging.LogRecord] = []

    with cli_file_log_capture(root.absolute(), abt_logger_only=True):
        handler = next(h for h in logging.getLogger("abt").handlers if isinstance(h, cli_logging.RotatingFileHandler))
        handler.handleError = failures.append  # type: ignore[method-assign]
        logging.getLogger("abt.test").warning("before the repoint")
        replacement = tmp_path / "repo.new"
        replacement.symlink_to(second)
        os.replace(replacement, root)
        logging.getLogger("abt.test").warning("after the repoint")

    assert failures == []
    assert "before the repoint" in (first / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "after the repoint" in (second / "logs" / "abt.log").read_text(encoding="utf-8")
    assert (second / "logs").stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="the rollover lock needs fcntl")
def test_a_rollover_waits_for_another_process_holding_the_rollover_lock(tmp_path: Path) -> None:
    import fcntl
    import threading

    path = tmp_path / "abt.log"
    handler = cli_logging.open_log_file_handler(path)
    done = threading.Event()
    try:
        other_process = os.open(tmp_path, os.O_RDONLY)
        try:
            fcntl.flock(other_process, fcntl.LOCK_EX)
            worker = threading.Thread(target=lambda: (handler.doRollover(), done.set()))
            worker.start()
            assert not done.wait(0.3)  # blocked behind the other rollover
        finally:
            os.close(other_process)  # releases the lock
        worker.join(timeout=5)
        assert done.is_set()
    finally:
        handler.close()
