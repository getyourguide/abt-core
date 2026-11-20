"""Tests for the git tools: the schema the model sees, input checks, and behaviour against real local repositories."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from abt.infra.module_loader import load_package_tools_module
from abt.packages.catalog import load_package_catalog

_PKG = Path(__file__).resolve().parent.parent
_WRITE_TOOLS = {
    "git_push",
    "git_commit",
    "git_create_branch",
    "git_file_content_write",
    "git_file_edit",
    "git_file_write",
    "git_lfs_pull",
}


@pytest.fixture(scope="module")
def tools():
    return load_package_tools_module(_PKG / "tools")


def _all(tools) -> list:
    return [getattr(tools, name) for name in tools.__all__]


def test_tool_names_carry_the_service_prefix_and_match_the_manifest(tools) -> None:
    """The model sees the bare function name, so ``log`` or ``diff`` would be ambiguous next to other packages."""
    catalog = load_package_catalog(_PKG)
    assert catalog is not None
    manifest = {tool.name for tool in catalog.iter_tools()}
    assert manifest == set(tools.__all__) == {t.name for t in _all(tools)}
    assert all(name.startswith("git_") for name in manifest)


def test_only_the_tools_that_change_state_are_write_tools(tools) -> None:
    """``git_deepen`` only fetches into the local clone, and ``git_log`` already does the same implicitly."""
    catalog = load_package_catalog(_PKG)
    assert catalog is not None
    assert {tool.name for tool in catalog.iter_tools() if tool.access == "write"} == _WRITE_TOOLS


def test_every_parameter_is_described_in_the_schema(tools) -> None:
    for tool in _all(tools):
        props = tool.args_schema.model_json_schema()["properties"]
        undocumented = [name for name, spec in props.items() if not spec.get("description")]
        assert not undocumented, f"{tool.name}: no description for {undocumented}"


def test_descriptions_say_what_to_use_next(tools) -> None:
    for tool in _all(tools):
        assert len(tool.description) >= 150, f"{tool.name} description is too thin to pick the tool from"
    assert "git_file_read" in tools.git_repo_search.description
    assert "git_show" in tools.git_log.description
    assert "git_file_edit" in tools.git_file_content_write.description
    assert "git_commit" in tools.git_push.description


def test_file_write_operation_is_a_closed_set_in_the_schema(tools) -> None:
    spec = tools.git_file_write.args_schema.model_json_schema()["properties"]["operation"]
    assert spec["enum"] == ["mkdir", "cp", "mv", "touch", "rm"]


@pytest.mark.parametrize(
    ("name", "kwargs", "needle"),
    [
        ("git_log", {"max_entries": 0}, "between 1 and 200"),
        ("git_log", {"max_entries": 201}, "between 1 and 200"),
        ("git_deepen", {"extra_commits": 0}, "between 1 and 1000"),
        ("git_file_read", {"path": "a", "lines": -1}, "must be 0 or more"),
        ("git_log", {"author": "--output=/tmp/x"}, "must not start with '-'"),
        ("git_push", {"branch": "--force"}, "must not start with '-'"),
    ],
)
def test_bad_input_is_refused_before_anything_runs(tools, name: str, kwargs: dict, needle: str) -> None:
    with patch("abt.packages.tool_exec.run_in_repo") as backend:
        out = getattr(tools, name).invoke({"repo_name": "acme___repo", **kwargs})
    assert needle in out
    assert out.startswith(("[ERROR]", "[INVALID]"))
    backend.assert_not_called()


# --- against real repositories -----------------------------------------------------------------------

pytestmark_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Ada",
    "GIT_AUTHOR_EMAIL": "ada@example.com",
    "GIT_COMMITTER_NAME": "Ada",
    "GIT_COMMITTER_EMAIL": "ada@example.com",
}


def _git(*args: str, cwd: Path, env: dict[str, str] | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env or _ENV)


@pytest.fixture()
def remote(tmp_path: Path) -> Path:
    """A bare remote with three commits by two authors on main."""
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    (work / "docs").mkdir()
    steps = [
        (
            "one",
            {
                "a.txt": "first\n",
                "docs/guide.md": "guide\n",
                "docs/no_newline.txt": "a\nb",
                "docs/indent.txt": "x\n    indented\nz\n",
            },
            "Ada",
        ),
        ("two", {"a.txt": "first\nsecond\n"}, "Grace"),
        ("three", {"a.txt": "first\nsecond\nthird\n"}, "Ada"),
    ]
    for message, files, author in steps:
        for name, content in files.items():
            (work / name).write_text(content, encoding="utf-8")
        env = {**_ENV, "GIT_AUTHOR_NAME": author, "GIT_COMMITTER_NAME": author}
        _git("add", ".", cwd=work)
        _git("commit", "-m", message, cwd=work, env=env)
    _git("push", "origin", "HEAD:main", cwd=work)
    return bare


@pytest.fixture()
def cloned(remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools) -> str:
    """A shallow (depth 1) clone of ``remote`` in an isolated workspace; returns its repo_name."""
    rrd = tmp_path / "target" / "run_results"
    rrd.mkdir(parents=True)
    monkeypatch.setattr("abt.infra.io.workspace.get_run_results_dir", lambda: rrd)
    out = tools.git_clone.invoke({"repo": f"https://fixtures.test{remote}", "branch": "main"})
    assert "[ERROR]" not in out, out
    return next(line.split("=", 1)[1].strip("'\"") for line in out.splitlines() if line.startswith("repo_name="))


@pytestmark_git
def test_diff_against_the_previous_commit_works_on_a_fresh_shallow_clone(tools, cloned: str) -> None:
    """``HEAD~1`` does not exist in a depth-1 clone; the tool must fetch it instead of failing with git's text."""
    out = tools.git_diff.invoke({"repo_name": cloned, "stat": True})
    assert "a.txt" in out
    assert "fatal" not in out


@pytestmark_git
def test_show_of_an_older_commit_deepens_a_shallow_clone(tools, cloned: str) -> None:
    out = tools.git_show.invoke({"repo_name": cloned, "ref": "HEAD~2"})
    assert out.startswith("commit ")
    assert "one" in out


@pytestmark_git
def test_log_shows_author_and_date_and_filters_combine(tools, cloned: str) -> None:
    everything = tools.git_log.invoke({"repo_name": cloned, "max_entries": 10})
    assert [line.split(" ", 3)[3] for line in everything.splitlines()[:3]] == ["three", "two", "one"]
    assert "Ada" in everything
    only_grace = tools.git_log.invoke({"repo_name": cloned, "max_entries": 10, "author": "Grace"})
    assert only_grace.splitlines()[0].endswith("Grace two")
    guide = tools.git_log.invoke({"repo_name": cloned, "max_entries": 10, "path": "docs/guide.md"})
    assert guide.splitlines()[0].endswith("Ada one")
    assert tools.git_log.invoke({"repo_name": cloned, "grep": "zzz-nothing"}) == "(no commits match)"


@pytestmark_git
def test_empty_results_say_what_was_searched(tools, cloned: str) -> None:
    assert (
        tools.git_repo_search.invoke({"repo_name": cloned, "pattern": "zzz_absent"}) == "(no matches for 'zzz_absent')"
    )
    scoped = tools.git_repo_search.invoke({"repo_name": cloned, "pattern": "zzz", "path": "docs", "glob": "*.md"})
    assert scoped == "(no matches for 'zzz' in docs with glob '*.md')"
    past = tools.git_file_read.invoke({"repo_name": cloned, "path": "a.txt", "start_line": 99})
    assert past == "(no lines: start_line 99 is past the end of a.txt, which has 3 lines)"
    # Indentation of the first line returned is part of the text a model copies into git_file_edit.
    indented = tools.git_file_read.invoke({"repo_name": cloned, "path": "docs/indent.txt", "start_line": 2, "lines": 1})
    assert indented == "    indented"
    # A last line without a trailing newline is still a line.
    unterminated = tools.git_file_read.invoke({"repo_name": cloned, "path": "docs/no_newline.txt", "start_line": 99})
    assert unterminated == "(no lines: start_line 99 is past the end of docs/no_newline.txt, which has 2 lines)"


@pytestmark_git
def test_an_invalid_regex_points_at_literal_and_literal_works(tools, cloned: str) -> None:
    bad = tools.git_repo_search.invoke({"repo_name": cloned, "pattern": "first("})
    assert bad.startswith("[ERROR]")
    assert "literal=True" in bad
    ok = tools.git_repo_search.invoke({"repo_name": cloned, "pattern": "first", "literal": True, "ignore_case": True})
    assert "a.txt" in ok


@pytestmark_git
def test_dir_list_marks_directories_and_hides_git_and_host_details(tools, cloned: str) -> None:
    listing = tools.git_dir_list.invoke({"repo_name": cloned})
    assert listing.splitlines() == ["a.txt", "docs/"]
    assert os.environ.get("USER", "no-such-user") not in listing
    nested = tools.git_dir_list.invoke({"repo_name": cloned, "recursive": True, "pattern": "*.md"})
    assert nested == "./docs/guide.md"
    empty = tools.git_dir_list.invoke({"repo_name": cloned, "path": "docs", "recursive": True, "pattern": "*.zzz"})
    assert empty == "(docs has no matching files)"


@pytestmark_git
def test_a_huge_diff_is_cut_at_the_response_limit_and_says_where_the_rest_is(
    tools, cloned: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ABT_TOOL_MAX_OUTPUT_BYTES", raising=False)
    tools.git_file_content_write.invoke({"repo_name": cloned, "path": "big.txt", "content": "line of text\n" * 20_000})
    out = tools.git_diff.invoke({"repo_name": cloned, "ref": "HEAD"})
    assert out == "(no differences between HEAD and the working tree)"  # untracked files are not in a diff
    tools.git_commit.invoke({"repo_name": cloned, "message": "big", "paths": "big.txt"})
    out = tools.git_diff.invoke({"repo_name": cloned, "ref": "HEAD~1"})
    assert len(out.encode()) < 76_000
    assert "[OUTPUT TRUNCATED at 75000 bytes" in out
    assert "git_file_read(repo_name=" in out


@pytestmark_git
def test_commit_and_push_reach_a_local_remote(
    tools, cloned: str, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CI runners have no git identity configured.
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "Ada")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "ada@example.com")
    assert tools.git_create_branch.invoke({"repo_name": cloned, "branch": "agent/change"}).startswith("[OK]")
    tools.git_file_edit.invoke({"repo_name": cloned, "path": "a.txt", "old_text": "third", "new_text": "3rd"})
    # A message that looks like a path is still a message.
    committed = tools.git_commit.invoke({"repo_name": cloned, "message": "/health: ~2x faster", "paths": "a.txt"})
    assert "1 file changed" in committed
    assert not tools.git_push.invoke({"repo_name": cloned, "branch": "agent/change"}).startswith("[ERROR]")
    heads = subprocess.run(["git", "branch", "--list"], cwd=remote, capture_output=True, text=True).stdout
    assert "agent/change" in heads


@pytestmark_git
def test_a_missing_branch_is_named_and_the_host_path_is_not_leaked(
    tools, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rrd = tmp_path / "target" / "run_results"
    rrd.mkdir(parents=True)
    monkeypatch.setattr("abt.infra.io.workspace.get_run_results_dir", lambda: rrd)
    out = tools.git_clone.invoke({"repo": f"https://fixtures.test{remote}", "branch": "no-such-branch"})
    assert "branch 'no-such-branch' does not exist" in out
    assert "Cloning into" not in out  # git's own line names the host's cache directory
    assert tools.git_clone.invoke({"repo": "acme/*", "max_repos": 0}).startswith(
        "[ERROR] max_repos must be between 1 and 50"
    )


@pytestmark_git
def test_a_clone_of_another_branch_deepens_that_branch(
    tools, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worktree is detached, so the branch to fetch must come from the remote ref, not default to main."""
    work = tmp_path / "work-dev"
    subprocess.run(["git", "clone", str(remote), str(work)], check=True, capture_output=True)
    _git("checkout", "-b", "dev", cwd=work)
    for name in ("dev1", "dev2"):
        (work / "a.txt").write_text(f"{name}\n", encoding="utf-8")
        _git("commit", "-am", name, cwd=work)
    _git("push", "origin", "dev", cwd=work)
    rrd = tmp_path / "target" / "run_results"
    rrd.mkdir(parents=True)
    monkeypatch.setattr("abt.infra.io.workspace.get_run_results_dir", lambda: rrd)
    out = tools.git_clone.invoke({"repo": f"https://fixtures.test{remote}", "branch": "dev"})
    name = next(line.split("=", 1)[1].strip("'\"") for line in out.splitlines() if line.startswith("repo_name="))
    shown = tools.git_show.invoke({"repo_name": name, "ref": "HEAD~1"})
    assert shown.startswith("commit ")
    assert "dev1" in shown


@pytestmark_git
def test_deepening_still_works_after_the_clone_gets_a_local_branch(
    tools, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented flow branches right after cloning; HEAD then names a branch the remote does not have."""
    work = tmp_path / "work-dev"
    subprocess.run(["git", "clone", str(remote), str(work)], check=True, capture_output=True)
    _git("checkout", "-b", "dev", cwd=work)
    for name in ("dev1", "dev2"):
        (work / "a.txt").write_text(f"{name}\n", encoding="utf-8")
        _git("commit", "-am", name, cwd=work)
    _git("push", "origin", "dev", cwd=work)
    rrd = tmp_path / "target" / "run_results"
    rrd.mkdir(parents=True)
    monkeypatch.setattr("abt.infra.io.workspace.get_run_results_dir", lambda: rrd)
    out = tools.git_clone.invoke({"repo": f"https://fixtures.test{remote}", "branch": "dev"})
    repo = next(line.split("=", 1)[1].strip("'\"") for line in out.splitlines() if line.startswith("repo_name="))
    assert tools.git_create_branch.invoke({"repo_name": repo, "branch": "agent/x"}).startswith("[OK]")
    assert "dev1" in tools.git_show.invoke({"repo_name": repo, "ref": "HEAD~1"})


def test_the_clone_error_never_names_the_host_directory(tools) -> None:
    import sys

    module = sys.modules[tools.git_clone.func.__module__]
    prefixed = RuntimeError(
        "git clone --bare failed: Cloning into bare repository '/host/cache/x.git'...\nfatal: Authentication failed"
    )
    text = module._clone_error_text(prefixed)
    assert "/host/cache" not in text
    assert "Authentication failed" in text


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"repo": "acme/name", "max_repos": 0}, "max_repos must be between 1 and 50"),
        ({"repo": "acme/name", "max_repos": 51}, "max_repos must be between 1 and 50"),
        ({"repo": "acme/name", "depth": -1}, "depth must be 0 or more"),
    ],
)
def test_clone_ranges_are_enforced_for_a_single_repository_too(tools, kwargs: dict, needle: str) -> None:
    import sys

    module = sys.modules[tools.git_clone.func.__module__]
    with patch.object(module, "_clone_single") as clone:
        out = tools.git_clone.invoke(kwargs)
    assert needle in out
    clone.assert_not_called()


def test_dir_list_hides_git_whether_it_is_a_file_or_a_directory(tools) -> None:
    import sys

    module = sys.modules[tools.git_dir_list.func.__module__]
    with patch.object(module, "run_in_repo", return_value=".git/\na.txt\ndocs/"):
        assert tools.git_dir_list.invoke({"repo_name": "acme___repo"}) == "a.txt\ndocs/"


@pytestmark_git
def test_a_filtered_log_does_not_deepen_and_says_the_clone_is_shallow(tools, cloned: str) -> None:
    """A short filtered result is normal, so it is no reason to fetch; but on a shallow clone it may be incomplete."""
    out = tools.git_log.invoke({"repo_name": cloned, "author": "Grace"})
    assert out.startswith("(no commits match in the fetched history, which is shallow")


@pytest.mark.parametrize(
    ("literal", "error", "hinted"),
    [
        (False, "[ERROR] Command failed (exit 2):\nrg: regex parse error:\n    first(", True),
        (False, "[ERROR] Command failed (exit 2):\ngrep: Unmatched ( or \\(", True),
        (True, "[ERROR] Command failed (exit 2):\nrg: regex parse error:\n    first(", False),
        (False, "[ERROR] Command failed (exit 2):\nrg: Invalid argument (os error 22)", False),
    ],
)
def test_the_literal_hint_is_for_regex_errors_of_regex_searches(tools, literal: bool, error: str, hinted: bool) -> None:
    import sys

    module = sys.modules[tools.git_repo_search.func.__module__]
    with patch.object(module, "run_in_repo", return_value=error):
        out = tools.git_repo_search.invoke({"repo_name": "acme___repo", "pattern": "first(", "literal": literal})
    assert ("pass literal=True" in out) is hinted


def test_a_log_that_fails_after_the_deepen_is_returned_as_the_error(tools) -> None:
    import sys

    module = sys.modules[tools.git_log.func.__module__]
    results = iter(["abc1234 2026-01-01 Ada one", "[ERROR] Command failed (exit 128):\nfatal: boom"])
    with (
        patch.object(module, "run_in_repo", side_effect=lambda *a, **k: next(results)),
        patch.object(module, "resolve_repo_dir", return_value=Path("/x")),
        patch.object(module, "is_shallow", return_value=True),
        patch.object(module, "deepen_clone", return_value="Deepened"),
    ):
        out = tools.git_log.invoke({"repo_name": "acme___repo", "max_entries": 5})
    assert out == "[ERROR] Command failed (exit 128):\nfatal: boom"


def test_file_write_refuses_an_operation_outside_the_list_even_when_called_directly(tools) -> None:
    out = tools.git_file_write.func(repo_name="acme___repo", operation="cat", path="a", destination="b")
    assert out.startswith("[ERROR] Unsupported operation 'cat'")
