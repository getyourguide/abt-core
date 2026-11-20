"""Write git tools (local repo mutations)."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from abt.infra.io.repo_lock import acquire_repo_lock, release_repo_lock
from abt.packages.tool_exec import (
    option_like_error,
    repo_lock_error,
    repos_root,
    resolve_in_repo,
    resolve_repo_dir,
    run_in_repo,
    shlex_quote,
)
from abt.packages.tool_output import ok_if_silent
from langchain_core.tools import tool

from ._common import failed


@tool(parse_docstring=True)
def git_push(repo_name: str, branch: str = "") -> str:
    """Push the commits made in this clone to a branch on the remote. This changes the remote repository.

    Use it after git_commit, normally with a branch created by git_create_branch, then open a pull request with
    the gh package's pull request tools. Pushing HEAD:<branch> is deliberate: git_clone checks out a detached HEAD, so commits live on
    HEAD and a plain ``git push origin <branch>`` would push nothing ("Everything up-to-date"). A shallow clone
    is unshallowed automatically when the remote rejects the push for that reason.

    Args:
        repo_name: The repo_name value returned by git_clone.
        branch: Remote branch to update. Empty pushes the current branch with its configured upstream, which a detached HEAD does not have.
    """
    if err := option_like_error("branch", branch):
        return err
    target = f" origin HEAD:{shlex_quote(branch)}" if branch.strip() else ""
    done = f"Pushed HEAD to {branch.strip()} on origin." if branch.strip() else "Pushed."
    return ok_if_silent(run_in_repo(repo_name, f"git push{target}".strip(), log_prefix="git_push"), done)


_WHITESPACE = re.compile(r"\s")


def _entry_exists(repo_dir: Path | str, path: str) -> bool:
    """Does ``path`` name something on disk? ``lexists``, so a broken symlink counts."""
    return isinstance(repo_dir, Path) and os.path.lexists(repo_dir / path)


def _is_one_pathspec(repo_name: str, literal: str) -> bool:
    """Would git read ``literal`` as a single pathspec?

    A path with a space in it need not exist on disk to be one path: it can be a
    *deletion* being staged, or a glob (``my dir/*.txt``). Nothing but git can tell
    those from two space-separated paths, so ask it -- ``--dry-run`` reports what
    ``git add`` would do without touching the index.
    """
    probe = run_in_repo(repo_name, f"git add --dry-run -- {shlex_quote(literal)}", log_prefix="git_commit")
    return not failed(probe)


def _stage_pathspecs(repo_name: str, paths: str) -> list[str]:
    """Split ``paths`` into one pathspec per file.

    ``commit`` takes *paths*, so several files can arrive in one string. A single path that
    genuinely contains a space still wins over the split: a staged deletion or a glob cannot
    be seen on disk, and only git can tell it is one pathspec.

    Returns ``[]`` for empty input rather than ``.``: a missing argument must not widen the
    commit to the whole worktree.
    """
    literal = paths.strip()
    if not literal:
        return []
    if not _WHITESPACE.search(literal):
        return [literal]

    repo_dir = resolve_repo_dir(repos_root(), repo_name)
    if _entry_exists(repo_dir, literal):
        return [literal]
    try:
        parts = shlex.split(literal)
    except ValueError:  # unbalanced quotes -- let git report on the raw string
        return [literal]
    if not parts:
        return [literal]
    # Every part is a real entry: unambiguously N paths, so skip the probe -- this is
    # the common multi-file commit, and it should cost no extra git call.
    if len(parts) > 1 and all(_entry_exists(repo_dir, part) for part in parts):
        return parts
    return [literal] if _is_one_pathspec(repo_name, literal) else parts


@tool(parse_docstring=True)
def git_commit(repo_name: str, message: str, paths: str = ".") -> str:
    """Stage files and create a local commit (git add, then git commit). Nothing leaves the clone until git_push.

    Review what you changed with git_diff before committing. Staging is limited to the paths you name, so a
    stray file in the clone does not get committed by accident.

    Args:
        repo_name: The repo_name value returned by git_clone.
        message: Commit message. A short summary line, optionally followed by a blank line and details.
        paths: Repo-relative paths to stage, space separated; quote a path that contains a space. Use . to stage everything.
    """
    pathspecs = _stage_pathspecs(repo_name, paths)
    if not pathspecs:
        return "[ERROR] `paths` is empty. Name the repo-relative paths to stage, space separated, or pass `.` to stage everything."
    quoted_paths = " ".join(shlex_quote(p) for p in pathspecs)
    add_result = run_in_repo(repo_name, f"git add {quoted_paths}", log_prefix="git_commit")
    if failed(add_result):
        return add_result
    return run_in_repo(repo_name, f"git commit -m {shlex_quote(message)}", log_prefix="git_commit")


@tool(parse_docstring=True)
def git_file_write(
    repo_name: str,
    operation: Literal["mkdir", "cp", "mv", "touch", "rm"],
    path: str,
    destination: str = "",
) -> str:
    """Create a directory, copy, move, touch or remove a file or directory in the clone. Removing is recursive.

    Edits to file contents belong to git_file_edit and git_file_content_write. Changes stay local until
    git_commit and git_push.

    Args:
        repo_name: The repo_name value returned by git_clone.
        operation: What to do: mkdir (with parents), cp, mv, touch or rm (recursive).
        path: Repo-relative path to act on; the source for cp and mv.
        destination: Repo-relative target. Required for cp and mv, ignored otherwise.
    """
    op = operation
    quoted = shlex_quote(path)
    if op == "mkdir":
        command = f"mkdir -p {quoted}"
    elif op == "touch":
        command = f"touch {quoted}"
    elif op == "rm":
        command = f"rm -rf {quoted}"
    elif op in ("cp", "mv"):
        if not destination.strip():
            return "[ERROR] destination is required for cp/mv."
        if err := _implicit_target_error(repo_name, path, destination):
            return err
        command = f"{op} {quoted} {shlex_quote(destination)}"
    else:
        # The schema's Literal already rules this out; the check keeps the allowlist closed for any other caller.
        return f"[ERROR] Unsupported operation {operation!r}. Use one of: mkdir, cp, mv, touch, rm."
    done = f"{op} {path}" + (f" -> {destination}" if op in {"cp", "mv"} else "")
    return ok_if_silent(run_in_repo(repo_name, command, log_prefix="git_file_write"), done)


@tool(parse_docstring=True)
def git_create_branch(repo_name: str, branch: str) -> str:
    """Create a new branch from the current commit and switch to it, before making changes you intend to push.

    Clones start on a detached HEAD, so create a branch first, then edit, git_commit, git_push that branch and
    open the pull request with the gh package's tools. Local only; git_push publishes it.

    Args:
        repo_name: The repo_name value returned by git_clone.
        branch: New branch name, for example agent/fix-timeout. It must not start with a dash.
    """
    if err := option_like_error("branch", branch):
        return err
    return ok_if_silent(
        run_in_repo(repo_name, f"git checkout -b {shlex_quote(branch)}", log_prefix="git_create_branch"),
        f"Created and checked out branch {branch}.",
    )


def _resolve_target(repo_name: str, path: str) -> tuple[Path | None, str | None]:
    """Resolve ``repo_name``/``path`` to an absolute path inside the clone, or return an error string.

    Symlinks are followed before the containment check, so the path returned is the one that gets written.
    """
    repo_dir_or_err = resolve_repo_dir(repos_root(), repo_name.strip())
    if isinstance(repo_dir_or_err, str):
        return None, f"[ERROR] {repo_dir_or_err}"
    target = resolve_in_repo(repo_dir_or_err, path)
    if isinstance(target, str):
        return None, f"[ERROR] {target}"
    return target, None


def _implicit_target_error(repo_name: str, path: str, destination: str) -> str | None:
    """``cp a.txt docs`` writes ``docs/a.txt``: if that is a committed symlink out of the repo, the copy goes through it."""
    dest, err = _resolve_target(repo_name, destination)
    if err:
        return err
    name = Path(path.rstrip("/")).name
    if dest is None or not dest.is_dir() or not name:
        return None
    return _resolve_target(repo_name, f"{destination.rstrip('/')}/{name}")[1]


def _squash_ws(text: str) -> str:
    return " ".join(text.split())


def _describe_size(full_path: Path) -> str:
    """Size for an error message. ``stat`` rather than a read: the file may be the very
    thing that is unreadable, and the size must not be what raises."""
    try:
        return f"{full_path.stat().st_size} bytes" if full_path.is_file() else "a new file"
    except OSError:
        return "size unknown"


def _read_exact(full_path: Path, path: str) -> tuple[str | None, str | None]:
    """Read a file byte-faithfully, or return an error string instead of raising.

    ``newline=""`` keeps CRLF intact so an anchor copied verbatim out of ``git_file_read``
    (raw ``cat``) matches, and a one-line edit cannot rewrite every line ending.
    """
    try:
        # Path.read_text(newline=) is 3.13+; this package supports 3.12.
        with full_path.open("r", encoding="utf-8", newline="") as fh:
            return fh.read(), None
    except UnicodeDecodeError:
        return None, f"[ERROR] {path} is not UTF-8 text, so it cannot be edited as text."
    except OSError as exc:
        return None, f"[ERROR] Could not read {path}: {exc.strerror or exc}."


def _locked(repo_name: str, work: Callable[[], str]) -> str:
    """Run ``work`` under the clone's repo lock, as ``run_in_repo`` does for every other tool.

    ``git_clone`` rebuilds the worktree under that lock; without it a write could land in a directory that is
    being replaced, and the repo is looked up inside it for the same reason. Only failing to take the lock is
    reported here (a bad name, a timeout, a filesystem error): an error from ``work`` is its own.
    """
    name = repo_name.strip()
    root = repos_root()
    try:
        lock = acquire_repo_lock(root, name)
    except (TimeoutError, ValueError) as exc:
        return repo_lock_error(root, name, exc)
    try:
        return work()
    finally:
        release_repo_lock(lock)


@tool(parse_docstring=True)
def git_file_edit(repo_name: str, path: str, old_text: str, new_text: str, expected_count: int = 1) -> str:
    """Replace an exact snippet inside an existing file, leaving the rest untouched.

    Prefer this over git_file_content_write for every change to a file that already exists. It carries only the
    snippet you are changing, so its cost does not grow with the file: a two-line change to a 1200-line file costs
    two lines here and all 1200 with git_file_content_write. To insert a block, anchor on the line you want to
    insert next to and repeat that anchor in new_text. Nothing is written unless old_text matches exactly
    expected_count times, so a too-generic snippet cannot rewrite the wrong place.

    Args:
        repo_name: The repo_name value returned by git_clone.
        path: Repo-relative path of an existing file.
        old_text: Exact text to find, including indentation, copied from git_file_read. Add surrounding lines to make it unique.
        new_text: Replacement text. Pass an empty string to delete the snippet.
        expected_count: How many occurrences you expect to replace, at least 1.
    """
    return _locked(repo_name, lambda: _edit_file(repo_name, path, old_text, new_text, expected_count))


def _edit_file(repo_name: str, path: str, old_text: str, new_text: str, expected_count: int) -> str:
    full_path, err = _resolve_target(repo_name, path)
    if err or full_path is None:
        return err or "[ERROR] Could not resolve path."
    if not old_text:
        return "[ERROR] old_text is required — it is the anchor that locates the edit."
    if expected_count < 1:
        # Without this, expected_count=0 matches a found count of 0 and reports [OK] for a no-op.
        return (
            f"[ERROR] expected_count must be at least 1 (got {expected_count}); nothing was written. "
            "An edit that replaces nothing is not an edit — pass the number of occurrences you want "
            "replaced."
        )
    if not full_path.is_file():
        return f"[ERROR] {path} does not exist. Use git_file_content_write to create a new file."

    original, read_err = _read_exact(full_path, path)
    if read_err or original is None:
        return read_err or f"[ERROR] Could not read {path}."
    found = original.count(old_text)
    if found != expected_count:
        if found == 0:
            near = _squash_ws(original).count(_squash_ws(old_text)) if _squash_ws(old_text) else 0
            hint = (
                f" {near} place(s) match once whitespace is ignored, so your indentation or line "
                "breaks differ — git_file_read that region and copy it verbatim."
                if near
                else " Read the file around the target first and copy the text exactly."
            )
            return f"[ERROR] old_text not found in {path}; nothing was written.{hint}"
        return (
            f"[ERROR] old_text matched {found} times in {path} (expected {expected_count}); nothing was "
            f"written. Add surrounding lines to make it unique, or pass expected_count={found} if you "
            "really mean all of them."
        )

    try:
        # Encoded before the file is opened for writing: a lone surrogate would otherwise truncate it.
        updated = original.replace(old_text, new_text).encode("utf-8")
    except UnicodeEncodeError:
        return f"[ERROR] new_text is not valid UTF-8 text; nothing was written to {path}."
    full_path.write_bytes(updated)
    delta = len(new_text) - len(old_text)
    return f"[OK] Replaced {found} occurrence(s) in {path} ({delta:+d} chars, file now {len(original) + delta * found})"


@tool(parse_docstring=True)
def git_file_content_write(repo_name: str, path: str, content: str | None = None) -> str:
    """Write a whole file in the clone, creating it or overwriting it.

    Every byte of content has to come out of one model response, so this is right for a new or small file and
    wrong for editing a large existing one: use git_file_edit for that. If the content does not arrive because
    the response was cut off, the call fails and says how to continue; do not retry it unchanged.

    Args:
        repo_name: The repo_name value returned by git_clone.
        path: Repo-relative file path; missing parent directories are created.
        content: The complete new file content.
    """
    return _locked(repo_name, lambda: _write_file(repo_name, path, content))


def _write_file(repo_name: str, path: str, content: str | None) -> str:
    full_path, err = _resolve_target(repo_name, path)
    if err or full_path is None:
        return err or "[ERROR] Could not resolve path."
    if content is None:
        # A truncated tool call: the response hit its output cap mid-``content``, the
        # unterminated string was dropped by the partial-JSON parser, and the call
        # arrived with only repo_name/path. Retrying reproduces it exactly.
        preamble = (
            f"[ERROR] No content argument arrived, so nothing was written to {path} ({_describe_size(full_path)}). "
            "This means the response ran out of room while restating the file, not that the file is "
            "unwritable. Do NOT retry this call unchanged — it will be cut off at the same place. "
        )
        if full_path.is_file():
            return preamble + (
                "Use git_file_edit to replace only the lines you are changing; its cost does not depend on "
                "how big the file is."
            )
        # git_file_edit needs an existing file, so for a new one it is not the way out.
        return preamble + (
            "The file does not exist yet, so git_file_edit cannot create it. Write a smaller first chunk "
            "with this tool, then append the rest with git_file_edit, anchoring on its last line."
        )
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        return f"[ERROR] content is not valid UTF-8 text; nothing was written to {path}."
    os.makedirs(full_path.parent, exist_ok=True)
    full_path.write_bytes(data)
    return f"[OK] Wrote {len(content)} chars to {path}"


@tool(parse_docstring=True)
def git_lfs_pull(repo_name: str) -> str:
    """Download the Git LFS files of the clone, whose working-tree copies are small pointer files until pulled.

    Use it when a file read returns text starting with "version https://git-lfs" instead of the real content.
    Requires git-lfs to be installed.

    Args:
        repo_name: The repo_name value returned by git_clone.
    """
    return ok_if_silent(run_in_repo(repo_name, "git lfs pull", log_prefix="git_lfs_pull"), "LFS pull completed.")


__all__ = [
    "git_commit",
    "git_create_branch",
    "git_file_content_write",
    "git_file_edit",
    "git_file_write",
    "git_lfs_pull",
    "git_push",
]
