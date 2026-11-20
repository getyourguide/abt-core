"""Tests for the file write tools -- ``file_edit`` and ``file_content_write``.

``file_edit`` exists for files too large to restate in one ``file_content_write`` call: the
output-token cap truncates ``content`` mid-string, so the call lands with only
``repo_name``/``path``.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from unittest.mock import patch

import pytest


def _repo(tmp_path: Path, name: str = "org___repo") -> Path:
    repo_dir = tmp_path / name
    (repo_dir / ".git").mkdir(parents=True)
    return repo_dir


@pytest.fixture
def repos_root(tmp_path: Path):
    with patch("tools.git_write.repos_root", return_value=tmp_path):
        yield tmp_path


# ---------------------------------------------------------------------------
# file_edit
# ---------------------------------------------------------------------------


def test_file_edit_replaces_a_unique_snippet(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("a: 1\nb: 2\nc: 3\n")

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "conf.yml", "old_text": "b: 2\n", "new_text": "b: 2\nb2: 22\n"}
    )

    assert result.startswith("[OK]")
    assert target.read_text() == "a: 1\nb: 2\nb2: 22\nc: 3\n"


def test_file_edit_inserts_by_anchoring_on_an_existing_line(repos_root: Path) -> None:
    """The insert idiom: repeat the anchor in ``new_text``."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "main.tf"
    target.write_text('resource "x" {\n  a = 1\n}\n')

    result = git_file_edit.invoke(
        {
            "repo_name": "org___repo",
            "path": "main.tf",
            "old_text": "  a = 1\n",
            "new_text": "  a = 1\n  b = 2\n",
        }
    )

    assert result.startswith("[OK]")
    assert target.read_text() == 'resource "x" {\n  a = 1\n  b = 2\n}\n'


def test_file_edit_cost_does_not_grow_with_the_file(repos_root: Path) -> None:
    """The whole point: a two-line edit to a file far past the output cap succeeds,
    because the call carries the snippet and not the file."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "big.tf"
    body = "".join(f'resource "r{i}" {{}}\n' for i in range(4000))
    target.write_text(body + "# TAIL\n")
    assert len(target.read_text()) > 60_000

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "big.tf", "old_text": "# TAIL\n", "new_text": "# TAIL\n# ADDED\n"}
    )

    assert result.startswith("[OK]")
    assert target.read_text().endswith("# TAIL\n# ADDED\n")


def test_file_edit_refuses_an_ambiguous_anchor_without_writing(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    original = "role: DataReader\nrole: DataReader\n"
    target.write_text(original)

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "conf.yml", "old_text": "role: DataReader\n", "new_text": "role: Owner\n"}
    )

    assert result.startswith("[ERROR]")
    assert "matched 2 times" in result
    assert "expected_count=2" in result
    assert target.read_text() == original, "an ambiguous edit must leave the file untouched"


def test_file_edit_honours_an_explicit_expected_count(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("x\nx\n")

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "conf.yml", "old_text": "x", "new_text": "y", "expected_count": 2}
    )

    assert result.startswith("[OK]")
    assert target.read_text() == "y\ny\n"


def test_file_edit_flags_a_whitespace_only_mismatch(repos_root: Path) -> None:
    """The commonest model error with an anchored edit is re-indenting the snippet.
    Saying so beats a bare "not found", which invites a blind retry."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("    role: DataReader\n")

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "conf.yml", "old_text": "role:  DataReader", "new_text": "role: Owner"}
    )

    assert result.startswith("[ERROR]")
    assert "whitespace is ignored" in result


def test_file_edit_reports_a_genuine_miss_plainly(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("a: 1\n")

    result = git_file_edit.invoke({"repo_name": "org___repo", "path": "conf.yml", "old_text": "zzz", "new_text": "yyy"})

    assert result.startswith("[ERROR]")
    assert "not found" in result
    assert "whitespace" not in result


def test_file_edit_points_at_file_content_write_for_a_missing_file(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    _repo(repos_root)

    result = git_file_edit.invoke({"repo_name": "org___repo", "path": "nope.yml", "old_text": "a", "new_text": "b"})

    assert result.startswith("[ERROR]")
    assert "file_content_write" in result


def test_file_edit_rejects_an_empty_anchor(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("a: 1\n")

    result = git_file_edit.invoke({"repo_name": "org___repo", "path": "conf.yml", "old_text": "", "new_text": "x"})

    assert result.startswith("[ERROR]")
    assert target.read_text() == "a: 1\n"


def test_file_edit_blocks_path_traversal(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    _repo(repos_root)
    outside = repos_root / "secret.txt"
    outside.write_text("keep me\n")

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "../../secret.txt", "old_text": "keep me", "new_text": "pwned"}
    )

    assert result.startswith("[ERROR]")
    assert outside.read_text() == "keep me\n"


# ---------------------------------------------------------------------------
# file_content_write
# ---------------------------------------------------------------------------


def test_file_content_write_still_writes_a_whole_file(repos_root: Path) -> None:
    from tools.git_write import git_file_content_write

    _repo(repos_root)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "new/f.txt", "content": "hello"})

    assert result == "[OK] Wrote 5 chars to new/f.txt"
    assert (repos_root / "org___repo/new/f.txt").read_text() == "hello"


def test_file_content_write_accepts_empty_content(repos_root: Path) -> None:
    """Truncating a file to empty is a legitimate write, and must stay distinct from
    the "argument never arrived" case below -- which is why the sentinel is None."""
    from tools.git_write import git_file_content_write

    target = _repo(repos_root) / "f.txt"
    target.write_text("old")

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "f.txt", "content": ""})

    assert result.startswith("[OK]")
    assert target.read_text() == ""


def test_file_content_write_is_actionable_when_content_is_truncated_away(repos_root: Path) -> None:
    """When the model's response hits its output cap, ``content`` never arrives. The error must say so,
    not surface as a bare pydantic ValidationError that the model retries until the run times out."""
    from tools.git_write import git_file_content_write

    target = _repo(repos_root) / "mock_bridge.tf"
    target.write_text("x" * 35_094)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "mock_bridge.tf"})

    assert result.startswith("[ERROR]")
    assert "35094 bytes" in result, "the size is the evidence that the file, not the tool, is the problem"
    assert "Do NOT retry" in result
    assert "file_edit" in result
    assert target.read_text() == "x" * 35_094, "a truncated call must not clobber the file"


def test_file_content_write_missing_content_on_a_new_file_says_so(repos_root: Path) -> None:
    from tools.git_write import git_file_content_write

    _repo(repos_root)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "brand/new.txt"})

    assert result.startswith("[ERROR]")
    assert "a new file" in result
    assert not (repos_root / "org/repo/brand/new.txt").exists()


def test_content_is_optional_in_the_tool_schema() -> None:
    """If ``content`` were still required, pydantic would reject a truncated call
    before the tool body ran and the model would never see the guidance above."""
    from tools.git_write import git_file_content_write

    required = git_file_content_write.args_schema.model_json_schema().get("required", [])
    assert "content" not in required
    assert "repo_name" in required and "path" in required


# ---------------------------------------------------------------------------
# Guardrails on the write path itself -- the [OK]-for-a-no-op and
# silent-corruption cases the first cut of these tools still allowed.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("expected", [0, -1])
def test_file_edit_refuses_an_expected_count_below_one(repos_root: Path, expected: int) -> None:
    """``expected_count=0`` must be refused: matching a found count of 0 would return ``[OK] Replaced 0
    occurrence(s)``, a success string for a write that never happened."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("a: 1\n")

    result = git_file_edit.invoke(
        {
            "repo_name": "org___repo",
            "path": "conf.yml",
            "old_text": "absent",
            "new_text": "x",
            "expected_count": expected,
        }
    )

    assert result.startswith("[ERROR]")
    assert "at least 1" in result
    assert target.read_text() == "a: 1\n"


def test_file_edit_preserves_crlf_line_endings(repos_root: Path) -> None:
    """A universal-newline read + write rewrote every line ending in a CRLF file, so a
    one-line edit produced a whole-file diff -- the thing file_edit exists to avoid."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "crlf.tf"
    target.write_bytes(b'resource "a" {\r\n  x = 1\r\n}\r\n')

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "crlf.tf", "old_text": "  x = 1\r\n", "new_text": "  x = 2\r\n"}
    )

    assert result.startswith("[OK]")
    assert target.read_bytes() == b'resource "a" {\r\n  x = 2\r\n}\r\n'


def test_file_edit_matches_an_anchor_copied_from_file_read(repos_root: Path) -> None:
    """``file_read`` is a raw ``cat``, so on a CRLF file the anchor the model copies
    carries ``\\r\\n``. The translating read turned the file's endings into ``\\n``, so that
    verbatim anchor could not match at all."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "crlf.yml"
    target.write_bytes(b"a: 1\r\nb: 2\r\n")
    anchor = target.read_bytes().decode("utf-8")[:6]  # exactly what `cat` would hand the model

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "crlf.yml", "old_text": anchor, "new_text": "a: 9\r\n"}
    )

    assert result.startswith("[OK]"), result


def test_file_edit_reports_a_binary_file_instead_of_raising(repos_root: Path) -> None:
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "logo.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xd8")

    result = git_file_edit.invoke({"repo_name": "org___repo", "path": "logo.png", "old_text": "PNG", "new_text": "JPG"})

    assert result.startswith("[ERROR]")
    assert "not UTF-8" in result
    assert target.read_bytes().startswith(b"\x89PNG")


def test_file_content_write_size_probe_survives_an_unreadable_file(repos_root: Path) -> None:
    """The truncation branch must report the size without reading the file, so an unreadable file is still explained."""
    import os

    from tools.git_write import git_file_content_write

    target = _repo(repos_root) / "img.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n")

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "img.png"})
    assert result.startswith("[ERROR]")
    assert "8 bytes" in result

    os.chmod(target, 0o000)
    try:
        locked = git_file_content_write.invoke({"repo_name": "org___repo", "path": "img.png"})
    finally:
        os.chmod(target, 0o600)  # owner-only is all the test needs; 0o644 trips CodeQL
    assert locked.startswith("[ERROR]")
    assert "file_edit" in locked


def test_file_content_write_does_not_send_a_new_file_to_file_edit(repos_root: Path) -> None:
    """file_edit refuses a file that does not exist, so telling the model to use it for a
    truncated *new* file bounced it between two tools with no way through."""
    from tools.git_write import git_file_content_write, git_file_edit

    _repo(repos_root)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "brand/new.tf"})
    assert result.startswith("[ERROR]")
    assert "a new file" in result
    assert "smaller first chunk" in result

    bounced = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "brand/new.tf", "old_text": "a", "new_text": "b"}
    )
    assert "does not exist" in bounced, "the advice above must not point back at this refusal"


# ---------------------------------------------------------------------------
# commit -- pathspec splitting
# ---------------------------------------------------------------------------


def _fake_git(valid_pathspecs: tuple[str, ...] = ()) -> tuple[object, list[str]]:
    """Stand in for git: ``add --dry-run`` accepts only ``valid_pathspecs``.

    That is the one thing `_stage_pathspecs` asks git -- "is this whole string a
    single pathspec you can match?" -- so faking it keeps the decision logic under
    test without needing a real worktree for every shape.
    """
    calls: list[str] = []

    def _run(repo_name: str, command: str, log_prefix: str = "") -> str:
        calls.append(command)
        if "--dry-run" in command:
            spec = shlex.split(command)[-1]
            if spec not in valid_pathspecs:
                return "[ERROR] Command failed (exit 128):\nfatal: pathspec did not match any files"
        return "ok"

    return _run, calls


def _split(repo_name: str, paths: str, *, valid: tuple[str, ...] = ()) -> tuple[list[str], list[str]]:
    from tools import git_write

    fake, calls = _fake_git(valid)
    with patch.object(git_write, "run_in_repo", fake):
        return git_write._stage_pathspecs(repo_name, paths), calls


def test_commit_splits_two_paths_into_two_pathspecs(repos_root: Path) -> None:
    """The production failure: `git add 'a b'` -> exit 128, pathspec did not match."""
    _repo(repos_root)
    specs, _ = _split("org___repo", "conf/a.yml infra/b.tf")
    assert specs == ["conf/a.yml", "infra/b.tf"]


def test_commit_does_not_ask_git_when_every_path_is_a_real_file(repos_root: Path) -> None:
    """The common multi-file commit must cost no extra git call."""
    repo_dir = _repo(repos_root)
    (repo_dir / "a.yml").write_text("a")
    (repo_dir / "b.tf").write_text("b")

    specs, calls = _split("org___repo", "a.yml b.tf")
    assert specs == ["a.yml", "b.tf"]
    assert calls == [], "two files that both exist need no --dry-run probe"


def test_commit_keeps_a_real_path_that_contains_a_space(repos_root: Path) -> None:
    """Splitting must not break the one case the old whole-string quoting got right."""
    repo_dir = _repo(repos_root)
    (repo_dir / "my file.txt").write_text("x")

    specs, calls = _split("org___repo", "my file.txt")
    assert specs == ["my file.txt"]
    assert calls == [], "a path that is right there on disk needs no probe"


def test_commit_keeps_a_spaced_path_that_is_being_deleted(repos_root: Path) -> None:
    """A staged deletion has no file on disk, so only git can say it is one path."""
    _repo(repos_root)
    specs, calls = _split("org___repo", "my file.txt", valid=("my file.txt",))
    assert specs == ["my file.txt"]
    assert any("--dry-run" in c for c in calls)


def test_commit_keeps_a_glob_inside_a_directory_that_contains_a_space(repos_root: Path) -> None:
    """Same root cause as the deletion: a pathspec is not a filesystem entry."""
    _repo(repos_root)
    specs, _ = _split("org___repo", "my dir/*.txt", valid=("my dir/*.txt",))
    assert specs == ["my dir/*.txt"]


def test_commit_honours_an_explicitly_quoted_path(repos_root: Path) -> None:
    _repo(repos_root)
    specs, _ = _split("org___repo", '"my file.txt" other.txt')
    assert specs == ["my file.txt", "other.txt"]


@pytest.mark.parametrize("paths", [".", "  .  "])
def test_commit_still_stages_everything_for_a_dot(repos_root: Path, paths: str) -> None:
    _repo(repos_root)
    specs, calls = _split("org___repo", paths)
    assert specs == ["."]
    assert calls == []


@pytest.mark.parametrize("paths", ["", "   "])
def test_commit_refuses_an_empty_paths_rather_than_widening_to_everything(repos_root: Path, paths: str) -> None:
    """`paths=""` must be refused before it reaches git.

    Mapping it to `.` here would answer a missing argument by staging the whole
    worktree -- the exact silent widening the splitter exists to prevent.
    """
    _repo(repos_root)
    specs, calls = _split("org___repo", paths)
    assert specs == []
    assert calls == []


def test_commit_leaves_an_unbalanced_quote_to_git(repos_root: Path) -> None:
    """shlex raises on `a "b`; returning the raw string lets git give the real error."""
    _repo(repos_root)
    specs, _ = _split("org___repo", 'a.yml "b.tf')
    assert specs == ['a.yml "b.tf']


def test_commit_splits_even_when_the_repo_cannot_be_resolved() -> None:
    """resolve_repo_dir returns an error *string* for an unknown repo -- not a Path."""
    specs, _ = _split("org/never-cloned", "a.yml b.tf")
    assert specs == ["a.yml", "b.tf"]


def test_commit_passes_each_path_to_git_add_separately(repos_root: Path) -> None:
    from tools import git_write

    repo_dir = _repo(repos_root)
    (repo_dir / "a.yml").write_text("a")
    (repo_dir / "b.tf").write_text("b")
    fake, calls = _fake_git()

    with patch.object(git_write, "run_in_repo", fake):
        git_write.git_commit.invoke({"repo_name": "org___repo", "message": "m", "paths": "a.yml b.tf"})

    assert calls[0] == "git add a.yml b.tf"


def test_commit_never_reaches_git_add_for_an_empty_paths(repos_root: Path) -> None:
    from tools import git_write

    _repo(repos_root)
    fake, calls = _fake_git()

    with patch.object(git_write, "run_in_repo", fake):
        result = git_write.git_commit.invoke({"repo_name": "org___repo", "message": "m", "paths": "  "})

    assert "[ERROR]" in result
    assert "`.`" in result, "the refusal must name the way to stage everything on purpose"
    assert calls == []


def test_commit_does_not_commit_after_a_staging_failure_that_printed_nothing(repos_root: Path) -> None:
    """Through the real executor: a failed exit with no output must not come back as ``""``, which
    ``commit`` would read as "staged fine" and go on to commit."""
    from unittest.mock import MagicMock

    from tools import git_write

    _repo(repos_root, "acme___repo")

    with (
        patch("abt.packages.tool_exec.repos_root", return_value=repos_root),
        patch(
            "abt.packages.tool_exec.run_capped",
            return_value=MagicMock(truncated=False, returncode=1, stdout="", stderr=""),
        ) as run,
    ):
        result = git_write.git_commit.invoke({"repo_name": "acme___repo", "message": "m", "paths": "."})

    assert result.startswith("[ERROR]")
    assert run.call_count == 1, "the commit must not run after a failed add"


def _invoke_silent_write(tool_name: str, args: dict, *, returncode: int, stderr: str, repos_root: Path) -> str:
    from unittest.mock import MagicMock

    from tools import git_write

    _repo(repos_root, "acme___repo")
    with (
        patch("abt.packages.tool_exec.repos_root", return_value=repos_root),
        patch(
            "abt.packages.tool_exec.run_capped",
            return_value=MagicMock(truncated=False, returncode=returncode, stdout="", stderr=stderr),
        ),
    ):
        return getattr(git_write, tool_name).invoke({"repo_name": "acme___repo", **args})


@pytest.mark.parametrize(
    ("tool_name", "args", "expected"),
    [
        ("git_push", {"branch": "refs/heads/PERF-1-agent"}, "[OK] Pushed HEAD to refs/heads/PERF-1-agent on origin."),
        ("git_push", {}, "[OK] Pushed."),
        ("git_create_branch", {"branch": "bot/fix"}, "[OK] Created and checked out branch bot/fix."),
        ("git_lfs_pull", {}, "[OK] LFS pull completed."),
        ("git_file_write", {"operation": "mkdir", "path": "a/b"}, "[OK] mkdir a/b"),
        ("git_file_write", {"operation": "mv", "path": "a", "destination": "b"}, "[OK] mv a -> b"),
    ],
)
def test_silent_git_write_success_is_stated_not_empty(repos_root: Path, tool_name, args, expected) -> None:
    """These succeed with an empty stdout (git confirms on stderr). The result must say so: an
    empty one is rejected by some providers and reads as "nothing happened" to the model."""
    out = _invoke_silent_write(tool_name, args, returncode=0, stderr="To origin\n", repos_root=repos_root)
    assert out == expected


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("git_push", {"branch": "refs/heads/PERF-1-agent"}),
        ("git_create_branch", {"branch": "bot/fix"}),
        ("git_lfs_pull", {}),
        ("git_file_write", {"operation": "rm", "path": "a"}),
    ],
)
@pytest.mark.parametrize("stderr", ["", "fatal: rejected\n"], ids=["silent-failure", "stderr-failure"])
def test_failed_git_write_is_never_reported_ok(repos_root: Path, tool_name, args, stderr) -> None:
    out = _invoke_silent_write(tool_name, args, returncode=1, stderr=stderr, repos_root=repos_root)
    assert out.startswith("[ERROR]")
    assert "[OK]" not in out


# ---------------------------------------------------------------------------
# containment: a cloned repo is attacker-controlled
# ---------------------------------------------------------------------------


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory next to the repos root, standing in for ~/.ssh or a config the agent must not touch."""
    path = tmp_path.parent / f"{tmp_path.name}_outside"
    path.mkdir()
    (path / "secret.txt").write_text("keep me\n")
    return path


def test_content_write_refuses_an_absolute_path(repos_root: Path, outside: Path) -> None:
    from tools.git_write import git_file_content_write

    _repo(repos_root)
    target = outside / "abs.txt"

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": str(target), "content": "PWN"})

    assert result.startswith("[ERROR]")
    assert not target.exists()


@pytest.mark.parametrize("path", [".git/hooks/pre-commit", ".GIT/hooks/pre-commit", "sub/../.git/config"])
def test_content_write_refuses_anything_inside_dot_git(repos_root: Path, path: str) -> None:
    """A hook written here runs on the next ``git_commit``."""
    from tools.git_write import git_file_content_write

    repo = _repo(repos_root)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": path, "content": "#!/bin/sh\n"})

    assert result.startswith("[ERROR]")
    assert list((repo / ".git").iterdir()) == []


def test_content_write_refuses_a_symlinked_parent_that_leaves_the_repo(repos_root: Path, outside: Path) -> None:
    from tools.git_write import git_file_content_write

    repo = _repo(repos_root)
    (repo / "docs").symlink_to(outside, target_is_directory=True)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "docs/pwn.txt", "content": "PWN"})

    assert result.startswith("[ERROR]")
    assert not (outside / "pwn.txt").exists()


def test_content_write_refuses_a_symlink_into_dot_git(repos_root: Path) -> None:
    from tools.git_write import git_file_content_write

    repo = _repo(repos_root)
    (repo / "meta").symlink_to(repo / ".git", target_is_directory=True)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "meta/hooks/pre-commit", "content": "x"})

    assert result.startswith("[ERROR]")
    assert not (repo / ".git" / "hooks").exists()


def test_file_edit_refuses_a_symlink_to_a_file_outside_the_repo(repos_root: Path, outside: Path) -> None:
    from tools.git_write import git_file_edit

    repo = _repo(repos_root)
    (repo / "notes.txt").symlink_to(outside / "secret.txt")

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "notes.txt", "old_text": "keep me", "new_text": "pwned"}
    )

    assert result.startswith("[ERROR]")
    assert (outside / "secret.txt").read_text() == "keep me\n"


def test_a_symlink_that_stays_inside_the_repo_is_still_writable(repos_root: Path) -> None:
    from tools.git_write import git_file_content_write

    repo = _repo(repos_root)
    (repo / "real").mkdir()
    (repo / "alias").symlink_to(repo / "real", target_is_directory=True)

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "alias/new.txt", "content": "ok"})

    assert result.startswith("[OK]")
    assert (repo / "real" / "new.txt").read_text() == "ok"


@pytest.fixture
def exec_repos_root(repos_root: Path):
    """``git_file_write`` runs through ``tool_exec``, which resolves clones from its own ``repos_root``."""
    with patch("abt.packages.tool_exec.repos_root", return_value=repos_root):
        yield repos_root


@pytest.mark.parametrize("operation", ["cp", "mv"])
def test_a_copy_or_move_into_a_directory_does_not_write_through_a_symlink_that_leaves_the_repo(
    exec_repos_root: Path, outside: Path, operation: str
) -> None:
    """``cp a.txt docs`` writes ``docs/a.txt``; here that name is a committed link to a file outside the clone."""
    from tools.git_write import git_file_write

    repo = _repo(exec_repos_root, "org___repo")
    (repo / "a.txt").write_text("PWN\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.txt").symlink_to(outside / "secret.txt")

    result = git_file_write.invoke(
        {"repo_name": "org___repo", "operation": operation, "path": "a.txt", "destination": "docs"}
    )

    assert result.startswith("[ERROR]")
    assert (outside / "secret.txt").read_text() == "keep me\n"
    assert (repo / "a.txt").exists()


def test_a_copy_into_an_ordinary_directory_still_works(exec_repos_root: Path) -> None:
    from tools.git_write import git_file_write

    repo = _repo(exec_repos_root, "org___repo")
    (repo / "a.txt").write_text("hi\n")
    (repo / "docs").mkdir()

    result = git_file_write.invoke(
        {"repo_name": "org___repo", "operation": "cp", "path": "a.txt", "destination": "docs"}
    )

    assert result.startswith("[OK]")
    assert (repo / "docs" / "a.txt").read_text() == "hi\n"


# ---------------------------------------------------------------------------
# repo_name is model input: it must stay inside the repos root and the write goes under the repo lock
# ---------------------------------------------------------------------------


@pytest.fixture
def project_outside_repos(repos_root: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A git checkout that is not a clone: the abt project itself, whose files the agent must never edit."""
    project = tmp_path_factory.mktemp("project")
    (project / ".git").mkdir()
    (project / "agent.md").write_text("tools: [safe]\n")
    return project


def _escapes(project: Path, repos_root: Path) -> list[str]:
    return ["../" * len(repos_root.relative_to(repos_root.anchor).parts) + str(project).lstrip("/"), str(project)]


def test_file_edit_refuses_a_repo_name_that_is_a_path(repos_root: Path, project_outside_repos: Path) -> None:
    from tools.git_write import git_file_edit

    for repo_name in _escapes(project_outside_repos, repos_root):
        result = git_file_edit.invoke(
            {"repo_name": repo_name, "path": "agent.md", "old_text": "safe", "new_text": "safe, shell"}
        )
        assert result.startswith("[ERROR]"), repo_name
        assert (project_outside_repos / "agent.md").read_text() == "tools: [safe]\n"


def test_file_content_write_refuses_a_repo_name_that_is_a_path(repos_root: Path, project_outside_repos: Path) -> None:
    from tools.git_write import git_file_content_write

    for repo_name in _escapes(project_outside_repos, repos_root):
        result = git_file_content_write.invoke({"repo_name": repo_name, "path": "planted.md", "content": "x"})
        assert result.startswith("[ERROR]"), repo_name
        assert not (project_outside_repos / "planted.md").exists()


@pytest.mark.parametrize("tool_name", ["git_file_edit", "git_file_content_write"])
def test_file_writes_wait_for_the_repo_lock(repos_root: Path, tool_name: str) -> None:
    """``git_clone`` rebuilds the worktree under this lock; the other write tools already take it."""
    from abt.infra.io.repo_lock import acquire_repo_lock, release_repo_lock

    import tools.git_write as git_write

    target = _repo(repos_root) / "conf.yml"
    target.write_text("a: 1\n")
    args = {"repo_name": "org___repo", "path": "conf.yml"}
    args |= {"old_text": "a: 1", "new_text": "a: 2"} if tool_name == "git_file_edit" else {"content": "a: 2\n"}

    lock = acquire_repo_lock(repos_root, "org___repo")
    try:
        with patch("abt.infra.io.repo_lock._LOCK_TIMEOUT", 0.2):
            result = getattr(git_write, tool_name).invoke(args)
    finally:
        release_repo_lock(lock)

    assert result.startswith("[ERROR]")
    assert "lock" in result
    assert target.read_text() == "a: 1\n"


@pytest.mark.parametrize("repo_name", ["a" * 300, "no___such_repo"])
@pytest.mark.parametrize("tool_name", ["git_file_edit", "git_file_content_write"])
def test_file_writes_validate_repo_name_before_taking_the_lock(
    repos_root: Path, tool_name: str, repo_name: str
) -> None:
    """An over-long name must not reach ``mkdir`` (``ENAMETOOLONG``), and a bogus one must not leave a lock dir."""
    import tools.git_write as git_write

    args = {"repo_name": repo_name, "path": "f.txt"}
    args |= {"old_text": "a", "new_text": "b"} if tool_name == "git_file_edit" else {"content": "x"}

    result = getattr(git_write, tool_name).invoke(args)

    assert result.startswith("[ERROR]")
    assert not list(repos_root.glob(".lock-*"))


def test_file_edit_keeps_the_file_when_new_text_cannot_be_encoded(repos_root: Path) -> None:
    """A lone surrogate used to fail after the file was opened for writing, truncating it."""
    from tools.git_write import git_file_edit

    target = _repo(repos_root) / "conf.yml"
    target.write_text("a: 1\nb: 2\n")

    result = git_file_edit.invoke(
        {"repo_name": "org___repo", "path": "conf.yml", "old_text": "b: 2", "new_text": "b: \ud800"}
    )

    assert result.startswith("[ERROR]")
    assert "not valid UTF-8" in result
    assert target.read_text() == "a: 1\nb: 2\n"


def test_file_content_write_keeps_the_file_when_content_cannot_be_encoded(repos_root: Path) -> None:
    from tools.git_write import git_file_content_write

    target = _repo(repos_root) / "conf.yml"
    target.write_text("keep me\n")

    result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "conf.yml", "content": "x\ud800"})

    assert result.startswith("[ERROR]")
    assert "not valid UTF-8" in result
    assert target.read_text() == "keep me\n"


def test_an_error_inside_a_write_is_not_reported_as_a_lock_problem(repos_root: Path) -> None:
    """Only failing to take the lock is turned into ``[ERROR]``; anything else from the write propagates."""
    from tools.git_write import git_file_content_write

    _repo(repos_root)
    with patch("tools.git_write._write_file", side_effect=ValueError("boom")), pytest.raises(ValueError, match="boom"):
        git_file_content_write.invoke({"repo_name": "org___repo", "path": "f.txt", "content": "x"})


@pytest.mark.parametrize("tool_name", ["git_file_edit", "git_file_content_write"])
def test_file_writes_report_a_lock_that_cannot_be_created(repos_root: Path, tool_name: str) -> None:
    """A read-only or full workspace must not raise out of the tool or name host paths."""
    import tools.git_write as git_write

    _repo(repos_root)
    args = {"repo_name": "org___repo", "path": "f.txt"}
    args |= {"old_text": "a", "new_text": "b"} if tool_name == "git_file_edit" else {"content": "x"}

    repos_root.chmod(0o500)
    try:
        result = getattr(git_write, tool_name).invoke(args)
    finally:
        repos_root.chmod(0o700)

    assert result.startswith("[ERROR]")
    assert "Permission denied" in result
    assert str(repos_root) not in result


def test_a_stray_file_at_the_lock_path_is_reported_not_raised(repos_root: Path) -> None:
    from tools.git_write import git_file_content_write

    _repo(repos_root)
    (repos_root / ".lock-org___repo").write_text("not a directory")

    with patch("abt.infra.io.repo_lock._LOCK_TIMEOUT", 0.2):
        result = git_file_content_write.invoke({"repo_name": "org___repo", "path": "f.txt", "content": "x"})

    assert result.startswith("[ERROR]")
