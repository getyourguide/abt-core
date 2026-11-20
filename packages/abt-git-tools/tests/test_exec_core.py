"""Tests for shared git command execution helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def test_validate_allowed_git() -> None:
    from tools._exec_core import validate_command

    assert validate_command("git log --oneline -10", ("git", "rg")) is None


def test_validate_disallows_unknown_command() -> None:
    from tools._exec_core import validate_command

    err = validate_command("curl http://evil.com", ("git", "rg"))
    assert err is not None
    assert "not allowed" in err


def test_validate_blocks_absolute_path() -> None:
    from tools._exec_core import validate_command

    assert validate_command("cat /etc/passwd", ("cat",)) is not None


def test_validate_allows_relative_path() -> None:
    from tools._exec_core import validate_command

    assert validate_command("cat dags/my_dag.py", ("cat",)) is None


def test_resolve_repo_dir_found(tmp_path: Path) -> None:
    from tools._exec_core import resolve_repo_dir

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___my-repo"
    (repo / ".git").mkdir(parents=True)

    result = resolve_repo_dir(repos_root, "acme___my-repo")
    assert isinstance(result, Path)
    assert result == repo


def test_resolve_repo_dir_not_found(tmp_path: Path) -> None:
    from tools._exec_core import resolve_repo_dir

    repos_root = tmp_path / "repos"
    repos_root.mkdir()
    result = resolve_repo_dir(repos_root, "acme___missing")
    assert isinstance(result, str)
    assert "not found" in result
    assert "clone" in result


def test_truncate_short_output() -> None:
    from tools._exec_core import truncate_output

    assert truncate_output("hello world") == "hello world"


@patch("abt.packages.tool_exec.repos_root")
def test_run_in_repo_runs_command(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import run_in_repo

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)
    mock_root.return_value = repos_root

    with patch("abt.packages.tool_exec.run_capped") as mock_run:
        mock_run.return_value = MagicMock(truncated=False, returncode=0, stdout="main\n", stderr="")
        result = run_in_repo("acme___repo", "git branch --show-current")

    assert "main" in result


@patch("abt.packages.tool_exec.repos_root")
def test_run_in_repo_invalid_command(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import run_in_repo

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)
    mock_root.return_value = repos_root

    result = run_in_repo("acme___repo", "curl http://evil.com")
    assert "[INVALID COMMAND]" in result


_FAKE_PAT = "fake-credential-0123456789"


@pytest.mark.parametrize(
    ("command", "token_vars", "header"),
    [
        ("git fetch origin", False, True),
        ("git branch --show-current", False, False),
        ("gh pr list", True, False),
        ("grep -rn main .", False, False),
    ],
)
@patch("abt.packages.tool_exec.repos_root")
def test_run_in_repo_hands_the_token_only_to_the_program_that_needs_it(
    mock_root: MagicMock,
    command: str,
    token_vars: bool,
    header: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools._exec_core import run_in_repo

    repos_root = tmp_path / "repos"
    (repos_root / "acme___repo" / ".git").mkdir(parents=True)
    mock_root.return_value = repos_root
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", _FAKE_PAT)

    with patch("abt.packages.tool_exec.run_capped") as mock_run:
        mock_run.return_value = MagicMock(truncated=False, returncode=0, stdout="ok\n", stderr="")
        run_in_repo("acme___repo", command)

    argv, env = mock_run.call_args.args[0], mock_run.call_args.kwargs["env"]
    assert _FAKE_PAT not in " ".join(argv)
    assert (env.get("GH_TOKEN") == _FAKE_PAT) is token_vars
    assert (env.get("GITHUB_TOKEN") == _FAKE_PAT) is token_vars
    assert any(v.startswith("Authorization:") for k, v in env.items() if k.startswith("GIT_CONFIG_VALUE")) is header
    assert not [k for k, v in env.items() if _FAKE_PAT in v and k not in ("GH_TOKEN", "GITHUB_TOKEN")]


@pytest.mark.parametrize(
    "command",
    [
        "git var -l",
        "git var --list",
        "git -C . var -l",
        "git env--helper --type=bool GIT_CONFIG_VALUE_0",
        "git config -l",
        "git config --list",
        "git config --get-regexp extraheader",
        "git -c alias.x=!env x",
    ],
)
def test_commands_that_print_effective_or_env_config_are_refused(command: str, tmp_path: Path) -> None:
    from tools._exec_core import run_in_repo, validate_command

    assert validate_command(command, ("git",)) is not None
    with (
        patch("abt.packages.tool_exec.repos_root", return_value=tmp_path),
        patch("abt.packages.tool_exec.run_capped") as mock_run,
    ):
        result = run_in_repo("acme___repo", command)

    assert result.startswith("[INVALID COMMAND]")
    mock_run.assert_not_called()


def test_repo_search_command_prefers_rg(monkeypatch) -> None:
    from tools._exec_core import repo_search_command

    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/rg" if cmd == "rg" else None)
    assert repo_search_command("foo", "src/") == "rg -n -C2 -- foo src/"


def test_repo_search_command_grep_fallback(monkeypatch) -> None:
    from tools._exec_core import repo_search_command

    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    assert repo_search_command("foo", "src/") == "grep -rEn -C2 --exclude-dir=abt_tool_output -- foo src/"


@patch("abt.packages.tool_exec.repos_root")
def test_run_in_repo_no_match_ok(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import run_in_repo

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)
    mock_root.return_value = repos_root

    with patch("abt.packages.tool_exec.run_capped") as mock_run:
        mock_run.return_value = MagicMock(truncated=False, returncode=1, stdout="", stderr="")
        result = run_in_repo("acme___repo", "grep -rEl missing .", no_match_ok=True)

    assert result == ""


# ---------------------------------------------------------------------------
# deepen_clone
# ---------------------------------------------------------------------------


@patch("abt.packages.tool_exec.repos_root")
def test_deepen_clone_shallow_repo(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import deepen_clone

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/deepen\n")
    (repo / ".git" / "shallow").write_text("abc123\n")
    mock_root.return_value = repos_root

    with patch("abt.packages.tool_exec.run_capped") as mock_run:
        mock_run.return_value = MagicMock(truncated=False, returncode=0, stdout="", stderr="")
        result = deepen_clone("acme___repo", extra_commits=50)

    assert "Deepened" in result
    cmd = mock_run.call_args[1].get("args", mock_run.call_args[0][0]) if mock_run.call_args[0] else []
    if not cmd:
        cmd = mock_run.call_args[0][0]
    assert "--deepen=50" in cmd
    assert "origin" in cmd
    assert "feature/deepen" in cmd


@pytest.mark.skipif(sys.platform == "win32", reason="the git shim is a POSIX shell script")
@patch("abt.packages.tool_exec.repos_root")
def test_deepen_clone_local_git_calls_never_see_an_inherited_token(
    mock_root: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from tools._exec_core import deepen_clone

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git" / "shallow").write_text("abc123\n")
    mock_root.return_value = repos_root

    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    seen = tmp_path / "seen"
    seen.mkdir()
    shim = shim_dir / "git"
    shim.write_text(f'#!/bin/sh\nenv > "{seen}/$1.env"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_TOKEN", _FAKE_PAT)
    monkeypatch.setenv("GITHUB_TOKEN", _FAKE_PAT)

    deepen_clone("acme___repo", extra_commits=5)

    local = (seen / "for-each-ref.env").read_text()
    assert "GIT_PAGER=cat" in local
    assert _FAKE_PAT not in local
    assert base64.b64encode(f"x-access-token:{_FAKE_PAT}".encode()).decode() not in local
    assert "GH_TOKEN" not in local and "GITHUB_TOKEN" not in local
    # The shim fetch is the one process that is meant to authenticate.
    assert "http.https://github.com/.extraheader" in (seen / "fetch.env").read_text()


@patch("abt.packages.tool_exec.repos_root")
def test_deepen_clone_already_full(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import deepen_clone

    repos_root = tmp_path / "repos"
    repo = repos_root / "acme___repo"
    (repo / ".git").mkdir(parents=True)
    mock_root.return_value = repos_root

    result = deepen_clone("acme___repo", extra_commits=50)
    assert "already has full history" in result


@patch("abt.packages.tool_exec.repos_root")
def test_deepen_clone_invalid_extra_commits(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import deepen_clone

    mock_root.return_value = tmp_path / "repos"
    result = deepen_clone("acme___repo", extra_commits=0)
    assert "[INVALID]" in result


@patch("abt.packages.tool_exec.repos_root")
def test_deepen_clone_repo_not_found(mock_root: MagicMock, tmp_path: Path) -> None:
    from tools._exec_core import deepen_clone

    repos_root = tmp_path / "repos"
    repos_root.mkdir(parents=True)
    mock_root.return_value = repos_root

    result = deepen_clone("acme___missing", extra_commits=50)
    assert "[ERROR]" in result
    assert "not found" in result
