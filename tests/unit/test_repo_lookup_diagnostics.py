"""Diagnostics for a repo that ``clone`` reports as ready but the read tools cannot find.

``resolve_repo_dir`` logs pid/thread and raw exists()/is_dir() checks on every miss, so an
occurrence can be diagnosed from logs instead of reproduced live.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from abt.packages.tool_exec import resolve_repo_dir


def test_resolve_repo_dir_hit_logs_nothing(tmp_path: Path, caplog) -> None:
    repo_dir = tmp_path / "owner___repo"
    (repo_dir / ".git").mkdir(parents=True)

    with caplog.at_level(logging.WARNING):
        result = resolve_repo_dir(tmp_path, "owner___repo")

    assert result == repo_dir
    assert not caplog.records


def test_resolve_repo_dir_miss_logs_pid_thread_and_exists_checks(tmp_path: Path, caplog) -> None:
    other_repo = tmp_path / "owner___other"
    (other_repo / ".git").mkdir(parents=True)

    with caplog.at_level(logging.WARNING, logger="abt.packages.tool_exec"):
        result = resolve_repo_dir(tmp_path, "owner___missing")

    assert isinstance(result, str)
    assert "not found" in result
    assert "owner___other" in result  # still surfaced as a hint to the model

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    assert "[repo-lookup-miss]" in record.message
    assert f"pid={os.getpid()}" in record.message
    assert "thread=" in record.message
    assert "repo_name='owner___missing'" in record.message
    assert str(tmp_path) in record.message
    assert "root_is_dir=True" in record.message
    assert "target_exists=False" in record.message
    assert "dotgit_exists=False" in record.message
    assert "owner___other" in record.message


def test_resolve_repo_dir_miss_reports_root_not_a_dir(tmp_path: Path, caplog) -> None:
    """The repos root itself missing (e.g. a fresh, never-populated stateless scratch dir)
    is a distinct failure mode from "root exists but this one repo isn't in it" -- the log
    must be able to tell the two apart without needing to reproduce the failure live."""
    missing_root = tmp_path / "never-created"

    with caplog.at_level(logging.WARNING, logger="abt.packages.tool_exec"):
        result = resolve_repo_dir(missing_root, "owner___repo")

    assert "No repos cloned yet" in result
    record = caplog.records[0]
    assert "root_is_dir=False" in record.message
    assert "available=[]" in record.message
