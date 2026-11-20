"""Integration tests for abt-git-tools."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest


def _git_available() -> bool:
    return shutil.which("git") is not None


pytestmark = pytest.mark.integration

skip_no_git = pytest.mark.skipif(not _git_available(), reason="git not installed")


@pytest.fixture()
def local_bare_repo(tmp_path: Path) -> Path:
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)

    (work / "README.md").write_text("# Hello from integration test\n", encoding="utf-8")
    (work / "hello.py").write_text("print('hello')\n", encoding="utf-8")
    subdir = work / "src"
    subdir.mkdir()
    (subdir / "module.py").write_text("def greet(): return 'hi'\n", encoding="utf-8")

    env = {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "t@t.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "t@t.com",
    }
    full_env = {**os.environ, **env}
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True, env=full_env)
    subprocess.run(["git", "-C", str(work), "push", "origin", "HEAD:main"], check=True, capture_output=True)
    return bare


def _patch_rrd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rrd = tmp_path / "target" / "run_results"
    rrd.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("abt.infra.io.workspace.get_run_results_dir", lambda: rrd)


def _clone(repo_url: str, **kwargs) -> str:
    from tools.repo_clone import git_clone

    return git_clone.invoke({"repo": repo_url, **kwargs})


def _extract_repo_name(result: str) -> str:
    for line in result.splitlines():
        if line.startswith("repo_name="):
            return line.split("=", 1)[1].strip().strip("'\"")
    header = result.splitlines()[0]
    return header.split("Ready: ")[1].split(" @ ")[0]


@skip_no_git
def test_clone_and_read_file(local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    from tools.git_investigation import git_file_read

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")
    assert "[ERROR]" not in result
    repo_name = _extract_repo_name(result)
    content = git_file_read.invoke({"repo_name": repo_name, "path": "README.md"})
    assert "Hello from integration test" in content


@skip_no_git
def test_git_log_returns_commits(local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    from tools.git_investigation import git_log as log_tool

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")
    repo_name = _extract_repo_name(result)
    output = log_tool.invoke({"repo_name": repo_name, "max_entries": 10})
    assert "init" in output


@skip_no_git
def test_git_dir_list_finds_python_files(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    from tools.git_investigation import git_dir_list

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")
    repo_name = _extract_repo_name(result)
    files = git_dir_list.invoke({"repo_name": repo_name, "recursive": True, "pattern": "*.py"})
    assert "hello.py" in files
    assert "module.py" in files


@skip_no_git
def test_clone_survives_deleted_ambient_cwd(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: production hit ``fatal: Unable to read current working
    directory`` / ``remote helper 'https' aborted session`` from the bare-clone
    subprocess call, because it relied on the caller's *inherited* process cwd
    instead of pinning an explicit ``cwd``. A stateless run's scratch workspace
    (the ambient cwd at the time) can be torn down mid-run; the initial
    ``git clone --bare`` call is pinned to ``repos_root`` (freshly ``mkdir``'d
    under the repo lock, so always present), so it does not depend on the
    caller's cwd.

    Reproduces the exact failure mode: chdir into a directory, delete it out
    from under the process (matching a vanished stateless scratch dir), then
    clone. Before the fix this failed every time with the error above.
    """
    _patch_rrd(monkeypatch, tmp_path)
    original_cwd = os.getcwd()
    vanished_dir = tmp_path / "ambient-cwd-about-to-vanish"
    vanished_dir.mkdir()
    os.chdir(vanished_dir)
    shutil.rmtree(vanished_dir)
    try:
        result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")
    finally:
        os.chdir(original_cwd)
    assert "[ERROR]" not in result
    assert "Ready:" in result


@skip_no_git
def test_clone_idempotent_second_is_fetch(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    repo_url = f"https://fixtures.test{local_bare_repo}"
    r1 = _clone(repo_url, branch="main")
    assert "Ready:" in r1
    t0 = time.monotonic()
    r2 = _clone(repo_url, branch="main")
    assert "Ready:" in r2
    assert time.monotonic() - t0 < 5.0


@skip_no_git
def test_git_repo_search_finds_pattern(local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    from tools.git_investigation import git_repo_search

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")
    repo_name = _extract_repo_name(result)
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    files = git_repo_search.invoke({"repo_name": repo_name, "pattern": "greet", "path": "src/"})
    assert "module.py" in files


@skip_no_git
def test_git_repo_search_repo_not_cloned_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    from tools.git_investigation import git_log

    out = git_log.invoke({"repo_name": "acme___never-cloned", "max_entries": 5})
    assert "[ERROR]" in out
    assert "clone" in out


@skip_no_git
def test_push_after_commit_reaches_remote(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worktrees are checked out detached (see _create_worktree), so a commit made
    there only advances HEAD, not a local refs/heads/<branch>. A plain
    `git push origin <branch>` would push nothing ("Everything up-to-date"); push
    must use `HEAD:<branch>` instead."""
    _patch_rrd(monkeypatch, tmp_path)
    # Same idiom as the local_bare_repo fixture: the commit below goes through the
    # `commit` tool, which inherits the ambient env, and a CI runner has no global
    # git identity -- `git commit` then exits 128 with "Author identity unknown".
    for var, value in (
        ("GIT_AUTHOR_NAME", "test"),
        ("GIT_AUTHOR_EMAIL", "t@t.com"),
        ("GIT_COMMITTER_NAME", "test"),
        ("GIT_COMMITTER_EMAIL", "t@t.com"),
    ):
        monkeypatch.setenv(var, value)
    from tools.git_investigation import git_file_read
    from tools.git_write import git_commit, git_file_content_write, git_push
    from tools.repo_clone import git_clone

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")
    repo_name = _extract_repo_name(result)

    write_result = git_file_content_write.invoke(
        {"repo_name": repo_name, "path": "README.md", "content": "# Updated by push test\n"}
    )
    assert "[ERROR]" not in write_result

    commit_result = git_commit.invoke({"repo_name": repo_name, "message": "update readme", "paths": "."})
    assert "[ERROR]" not in commit_result

    push_result = git_push.invoke({"repo_name": repo_name, "branch": "main"})
    assert "[ERROR]" not in push_result
    assert "up-to-date" not in push_result.lower()

    remote_head = subprocess.run(
        ["git", "-C", str(local_bare_repo), "show", "refs/heads/main:README.md"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "Updated by push test" in remote_head

    second_clone = git_clone.invoke({"repo": f"https://fixtures.test{local_bare_repo}", "branch": "main"})
    assert "[ERROR]" not in second_clone
    content = git_file_read.invoke({"repo_name": _extract_repo_name(second_clone), "path": "README.md"})
    assert "Updated by push test" in content


@skip_no_git
def test_clone_sparse_checkout_limits_files(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_rrd(monkeypatch, tmp_path)
    from tools.git_investigation import git_file_read

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main", sparse_paths=["src/"])
    assert "[ERROR]" not in result
    assert "sparse" in result
    repo_name = _extract_repo_name(result)
    module_content = git_file_read.invoke({"repo_name": repo_name, "path": "src/module.py"})
    assert "greet" in module_content


@skip_no_git
def test_clone_reports_sparse_checkout_failure(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cone-mode git rejects glob patterns; that must surface instead of a full checkout reported as ready."""
    _patch_rrd(monkeypatch, tmp_path)

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main", sparse_paths=["src/*"])

    assert result.startswith("[ERROR]")
    assert "sparse-checkout failed" in result
    from tools.repo_clone import _worktree_root

    assert [p.name for p in _worktree_root().iterdir() if not p.name.startswith(".")] == []


@skip_no_git
def test_commit_stages_every_path_it_was_given(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two paths in one call must reach `git add` as two pathspecs."""
    _patch_rrd(monkeypatch, tmp_path)
    for var, value in (
        ("GIT_AUTHOR_NAME", "test"),
        ("GIT_AUTHOR_EMAIL", "t@t.com"),
        ("GIT_COMMITTER_NAME", "test"),
        ("GIT_COMMITTER_EMAIL", "t@t.com"),
    ):
        monkeypatch.setenv(var, value)
    from tools.git_write import git_commit, git_file_content_write

    repo_name = _extract_repo_name(_clone(f"https://fixtures.test{local_bare_repo}", branch="main"))
    for path, content in (
        ("README.md", "# two-path commit\n"),
        ("hello.py", "print('two-path commit')\n"),
        ("src/module.py", "def greet(): return 'left dirty on purpose'\n"),
    ):
        assert "[ERROR]" not in git_file_content_write.invoke(
            {"repo_name": repo_name, "path": path, "content": content}
        )

    result = git_commit.invoke({"repo_name": repo_name, "message": "two paths", "paths": "README.md hello.py"})
    assert "[ERROR]" not in result, result
    assert "2 files changed" in result

    # The third file must still be uncommitted -- scoping is the point of `paths`.
    from tools._exec_core import repos_root, resolve_repo_dir

    repo_dir = resolve_repo_dir(repos_root(), repo_name)
    assert isinstance(repo_dir, Path), repo_dir
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout
    assert "src/module.py" in status


def _commit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var, value in (
        ("GIT_AUTHOR_NAME", "test"),
        ("GIT_AUTHOR_EMAIL", "t@t.com"),
        ("GIT_COMMITTER_NAME", "test"),
        ("GIT_COMMITTER_EMAIL", "t@t.com"),
    ):
        monkeypatch.setenv(var, value)


def _repo_dir(repo_name: str) -> Path:
    from tools._exec_core import repos_root, resolve_repo_dir

    repo_dir = resolve_repo_dir(repos_root(), repo_name)
    assert isinstance(repo_dir, Path), repo_dir
    return repo_dir


@skip_no_git
def test_commit_stages_a_deletion_of_a_path_that_contains_a_space(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spaced path being *deleted* is one path, but nothing on disk says so.

    Checking only the filesystem split it into 'my' and 'file.txt' -> exit 128,
    on a shape that worked before ``paths`` was ever split.
    """
    _patch_rrd(monkeypatch, tmp_path)
    _commit_env(monkeypatch)
    from tools.git_write import git_commit, git_file_content_write

    repo_name = _extract_repo_name(_clone(f"https://fixtures.test{local_bare_repo}", branch="main"))
    git_file_content_write.invoke({"repo_name": repo_name, "path": "my file.txt", "content": "spaced\n"})
    assert "[ERROR]" not in git_commit.invoke({"repo_name": repo_name, "message": "add", "paths": "my file.txt"})

    (_repo_dir(repo_name) / "my file.txt").unlink()
    result = git_commit.invoke({"repo_name": repo_name, "message": "remove", "paths": "my file.txt"})
    assert "[ERROR]" not in result, result
    assert "1 file changed" in result, result


@skip_no_git
def test_commit_stages_a_glob_inside_a_directory_that_contains_a_space(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same root cause as the deletion: a glob is a pathspec, not a filesystem entry."""
    _patch_rrd(monkeypatch, tmp_path)
    _commit_env(monkeypatch)
    from tools.git_write import git_commit, git_file_content_write

    repo_name = _extract_repo_name(_clone(f"https://fixtures.test{local_bare_repo}", branch="main"))
    for name in ("a.txt", "b.txt"):
        git_file_content_write.invoke({"repo_name": repo_name, "path": f"my dir/{name}", "content": f"{name}\n"})
    git_file_content_write.invoke({"repo_name": repo_name, "path": "README.md", "content": "# untouched\n"})

    result = git_commit.invoke({"repo_name": repo_name, "message": "glob", "paths": "my dir/*.txt"})
    assert "[ERROR]" not in result, result
    assert "2 files changed" in result, result

    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=_repo_dir(repo_name), check=True, capture_output=True, text=True
    ).stdout
    assert "README.md" in status, "the glob must not have widened past 'my dir'"


@skip_no_git
def test_commit_refuses_an_empty_paths_instead_of_staging_the_worktree(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty ``paths`` must not become ``.``.

    git itself refused it ("empty string is not a valid pathspec ... use . instead");
    answering a missing argument by committing the whole worktree is the silent
    widening this tool exists to prevent.
    """
    _patch_rrd(monkeypatch, tmp_path)
    _commit_env(monkeypatch)
    from tools.git_write import git_commit, git_file_content_write

    repo_name = _extract_repo_name(_clone(f"https://fixtures.test{local_bare_repo}", branch="main"))
    for path in ("README.md", "hello.py"):
        git_file_content_write.invoke({"repo_name": repo_name, "path": path, "content": "# changed\n"})

    result = git_commit.invoke({"repo_name": repo_name, "message": "m", "paths": ""})
    assert "[ERROR]" in result, result

    repo_dir = _repo_dir(repo_name)
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout
    assert "README.md" in status and "hello.py" in status, "nothing may have been staged or committed"


@skip_no_git
def test_clone_cannot_reach_file_transport_through_a_rewrite(
    local_bare_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the production default, an ``insteadOf`` rewrite of an https URL to ``file://`` is refused by git."""
    _patch_rrd(monkeypatch, tmp_path)
    monkeypatch.delenv("GIT_ALLOW_PROTOCOL")

    result = _clone(f"https://fixtures.test{local_bare_repo}", branch="main")

    assert result.startswith("[ERROR]")
    assert "GIT_ALLOW_PROTOCOL=https:file" in result


@skip_no_git
def test_clone_through_an_ssh_rewrite_explains_the_protocol_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator whose git config rewrites https to ssh gets the fix, not git's bare refusal."""
    _patch_rrd(monkeypatch, tmp_path)
    config = tmp_path / "ssh.gitconfig"
    config.write_text('[url "ssh://git@host.invalid/"]\n\tinsteadOf = https://example.org/\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.delenv("GIT_ALLOW_PROTOCOL")

    result = _clone("https://example.org/acme/proj", branch="main")

    assert result.startswith("[ERROR]")
    assert "GIT_ALLOW_PROTOCOL=https:ssh" in result
    assert "transport 'ssh' not allowed" not in result
