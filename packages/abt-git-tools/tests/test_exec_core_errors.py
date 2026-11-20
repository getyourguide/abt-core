"""Tests for command failure formatting in exec core."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from tools._exec_core import run_in_repo


@patch("abt.packages.tool_exec.run_capped")
def test_run_in_repo_prefixes_nonzero_exit(mock_run: MagicMock, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)

    import abt.packages.tool_exec as tool_exec

    monkeypatch.setattr(tool_exec, "repos_root", lambda: repos_root)
    mock_run.return_value = MagicMock(truncated=False, returncode=1, stdout="", stderr="boom")

    out = run_in_repo("acme___repo", "git status", log_prefix="git:status")
    assert out.startswith("[ERROR]")
    assert "exit 1" in out
    assert "boom" in out
