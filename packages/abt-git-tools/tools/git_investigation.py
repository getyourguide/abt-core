"""Read-only git investigation tools."""

from __future__ import annotations

import re

from abt.packages.tool_exec import (
    deepen_clone,
    is_shallow,
    option_like_error,
    repo_search_command,
    repos_root,
    resolve_repo_dir,
    run_in_repo,
    shlex_quote,
)
from langchain_core.tools import tool

from ._common import failed, out_of_range, with_deepen

# rg: "regex parse error", grep -E: "Unmatched ( or \\(" / "Invalid regular expression" / "Invalid preceding regular expression".
_REGEX_ERROR = re.compile(
    r"regex parse error|Unmatched [(\[{)]|Invalid (?:preceding )?regular expression", re.IGNORECASE
)
_LOG_FORMAT = f"--date=short {shlex_quote('--format=%h %ad %an %s')}"


@tool(parse_docstring=True)
def git_repo_search(
    repo_name: str,
    pattern: str,
    path: str = ".",
    glob: str = "",
    ignore_case: bool = False,
    literal: bool = False,
) -> str:
    """Search the text of files in a cloned repo and get matching lines with line numbers and two lines of context.

    Use this to find where something is defined or used; follow up with git_file_read on a hit. Uses ripgrep when
    installed, else grep. A broad pattern in a large repo fills the output limit; narrow it with
    path or glob. When nothing matches, the result says so.

    Args:
        repo_name: The repo_name value returned by git_clone.
        pattern: Regular expression to look for. Set literal to search for text containing regex characters such as ( or [.
        path: Repo-relative file or directory to search. Defaults to the whole repo.
        glob: Only search files whose name matches this glob, for example *.py or **/migrations/*.sql. Without ripgrep only the file-name part of a path glob applies. Empty for all files.
        ignore_case: Match upper and lower case alike.
        literal: Treat pattern as plain text instead of a regular expression.
    """
    out = run_in_repo(
        repo_name,
        repo_search_command(pattern, path, glob=glob.strip(), ignore_case=ignore_case, literal=literal),
        log_prefix="git_repo_search",
        no_match_ok=True,
    )
    if not out.strip():
        scope = f" in {path}" if path.strip() not in ("", ".") else ""
        return f"(no matches for {pattern!r}{scope}{f' with glob {glob!r}' if glob.strip() else ''})"
    if not literal and failed(out) and _REGEX_ERROR.search(out):
        return f"{out}\nHint: pass literal=True to search for the text exactly as written."
    return out


@tool(parse_docstring=True)
def git_file_read(repo_name: str, path: str, lines: int = 0, start_line: int = 0) -> str:
    """Read a file from a cloned repo, whole or a range of lines.

    Use it on paths found with git_repo_search or git_dir_list. The output is the raw text, so a snippet can be
    copied verbatim into git_file_edit. A result cut at the output limit ends with a note naming where the rest
    is; re-reading from the start returns the same clipped text, so continue with start_line instead.

    Args:
        repo_name: The repo_name value returned by git_clone.
        path: Repo-relative file path.
        lines: Number of lines to read. 0 reads to the end of the file.
        start_line: 1-indexed line to start from. 0 starts at the beginning.
    """
    if lines < 0 or start_line < 0:
        return f"[ERROR] lines and start_line must be 0 or more, got lines={lines} and start_line={start_line}."
    quoted = shlex_quote(path)
    if start_line > 0:
        end = start_line + lines - 1 if lines > 0 else "$"
        command = f"sed -n {shlex_quote(f'{start_line},{end}p')} {quoted}"
    elif lines > 0:
        command = f"head -n {lines} {quoted}"
    else:
        command = f"cat {quoted}"
    out = run_in_repo(repo_name, command, log_prefix="git_file_read")
    if out or failed(out):
        return out
    # `sed -n '$='` counts a last line that has no trailing newline; `wc -l` would not.
    total = run_in_repo(repo_name, f"sed -n '$=' {quoted}", log_prefix="git_file_read")
    count = total.split()[0] if total.split() and total.split()[0].isdigit() else ""
    if start_line > 0 and count and int(count) > 0:
        return f"(no lines: start_line {start_line} is past the end of {path}, which has {count} lines)"
    return f"({path} is empty or has only whitespace)"


@tool(parse_docstring=True)
def git_log(
    repo_name: str,
    max_entries: int = 20,
    path: str = "",
    author: str = "",
    since: str = "",
    grep: str = "",
    ref: str = "",
) -> str:
    """List commits newest first as short hash, date, author and subject.

    Use it to see what changed recently, who touched a file, or when a change landed; open one commit with
    git_show. Without a filter, a shallow clone is deepened automatically when fewer commits than requested exist. Filters combine.
    Output ending with a note about shallow history means older commits exist remotely: call git_deepen.

    Args:
        repo_name: The repo_name value returned by git_clone.
        max_entries: Commits to list, 1-200.
        path: Only commits touching this repo-relative file or directory.
        author: Only commits whose author name or email contains this text.
        since: Only commits after this date, for example 2026-01-01 or 3 weeks ago.
        grep: Only commits whose message matches this regular expression.
        ref: Branch, tag or commit to start from. Defaults to the checked-out commit.
    """
    if err := out_of_range("max_entries", max_entries, 1, 200):
        return err
    for name, value in (("author", author), ("since", since), ("grep", grep), ("ref", ref)):
        if err := option_like_error(name, value):
            return err
    command = f"git log {_LOG_FORMAT} -{max_entries}"
    for flag, value in (("--author", author), ("--since", since), ("--grep", grep)):
        if value.strip():
            command += f" {flag}={shlex_quote(value.strip())}"
    if ref.strip():
        command += f" {shlex_quote(ref.strip())}"
    if path.strip():
        command += f" -- {shlex_quote(path.strip())}"

    def call() -> str:
        return run_in_repo(repo_name, command, log_prefix="git_log")

    def shallow() -> bool:
        repo_dir = resolve_repo_dir(repos_root(), repo_name.strip())
        return not isinstance(repo_dir, str) and is_shallow(repo_dir)

    result = with_deepen(repo_name, call)
    if failed(result):
        return result
    # With a filter, fewer than max_entries commits is a normal answer, not a sign of missing history.
    filtered = any(value.strip() for value in (author, since, grep, path))
    is_short = len(result.splitlines()) < max_entries
    if is_short and not filtered and shallow() and not failed(deepen_clone(repo_name, max_entries)):
        result = call()
        if failed(result):
            return result
        is_short = len(result.splitlines()) < max_entries
    if not result.strip():
        if shallow():
            return "(no commits match in the fetched history, which is shallow; git_deepen fetches more)"
        return "(no commits match)"
    if is_short and shallow():
        result += "\n(history is shallow: older commits exist on the remote; git_deepen fetches more)"
    return result


@tool(parse_docstring=True)
def git_diff(repo_name: str, ref: str = "HEAD~1", path: str = "", stat: bool = False) -> str:
    """Show what changed between a commit or ref and the current files, as a patch or a per-file summary.

    Use stat=True first on a large change to see which files changed and by how much, then call again with path
    for the patch you need: a full patch past the output limit is cut. Compares ref with the working tree, so it
    includes uncommitted edits. A range such as v1.2..v1.3 also works. A shallow clone is deepened automatically
    when ref is older than what was fetched.

    Args:
        repo_name: The repo_name value returned by git_clone.
        ref: Commit, branch, tag or range to compare against. Defaults to the previous commit (HEAD~1).
        path: Only this repo-relative file or directory.
        stat: Return the changed-file summary with line counts instead of the patch.
    """
    if err := option_like_error("ref", ref):
        return err
    tail = f" -- {shlex_quote(path)}" if path.strip() else ""
    flag = " --stat" if stat else ""
    command = f"git diff{flag} {shlex_quote(ref)}{tail}"
    out = with_deepen(repo_name, lambda: run_in_repo(repo_name, command, log_prefix="git_diff"))
    return out if out.strip() else f"(no differences between {ref} and the working tree)"


@tool(parse_docstring=True)
def git_show(repo_name: str, ref: str = "HEAD", stat: bool = True) -> str:
    """Show one commit: author, date, message and the files it changed.

    Use it on a hash from git_log. Keep stat=True unless you need the patch, and then
    prefer git_diff with a path, since a full patch can fill the output limit. A shallow clone is deepened
    automatically when the commit is not fetched yet.

    Args:
        repo_name: The repo_name value returned by git_clone.
        ref: Commit hash or ref. Defaults to HEAD.
        stat: Show the changed-file summary instead of the full patch.
    """
    if err := option_like_error("ref", ref):
        return err
    flag = " --stat" if stat else ""
    return with_deepen(
        repo_name, lambda: run_in_repo(repo_name, f"git show{flag} {shlex_quote(ref)}", log_prefix="git_show")
    )


@tool(parse_docstring=True)
def git_dir_list(repo_name: str, path: str = ".", recursive: bool = False, pattern: str = "") -> str:
    """List the entries of a directory in a cloned repo, directories marked with a trailing slash.

    Use it to find your way around before reading files. With recursive=True it lists every file below the path,
    which in a large repo is long: give pattern or a narrower path. The .git directory is never listed.

    Args:
        repo_name: The repo_name value returned by git_clone.
        path: Repo-relative directory. Defaults to the repo root.
        recursive: List all files below path instead of its direct entries.
        pattern: With recursive, only file names matching this glob, for example *.tf.
    """
    quoted = shlex_quote(path)
    if recursive:
        name_filter = f" -name {shlex_quote(pattern)}" if pattern.strip() else ""
        command = f"find {quoted} -type f -not -path '*/.git/*'{name_filter}"
    else:
        command = f"ls -1Ap {quoted}"
    out = run_in_repo(repo_name, command, log_prefix="git_dir_list")
    if failed(out):
        return out
    entries = sorted(line for line in out.splitlines() if line.strip() and line.strip().rstrip("/") != ".git")
    if not entries:
        return f"({path} has no {'matching files' if recursive else 'entries'})"
    return "\n".join(entries)


@tool(parse_docstring=True)
def git_deepen(repo_name: str, extra_commits: int = 50) -> str:
    """Fetch more commit history into a shallow clone.

    Clones are shallow by default, so older commits are missing. git_log, git_diff and git_show already deepen
    when they need to; call this directly to look further back, which is cheaper than cloning again with depth=0.
    Only changes the local clone.

    Args:
        repo_name: The repo_name value returned by git_clone.
        extra_commits: Additional commits to fetch, 1-1000.
    """
    if err := out_of_range("extra_commits", extra_commits, 1, 1000):
        return err
    return deepen_clone(repo_name, extra_commits)


__all__ = [
    "git_deepen",
    "git_diff",
    "git_dir_list",
    "git_file_read",
    "git_log",
    "git_repo_search",
    "git_show",
]
