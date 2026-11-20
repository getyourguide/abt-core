"""Write GitHub CLI tools (``gh`` mutations): open, update, review, merge and comment."""

from __future__ import annotations

from typing import Literal

from abt.packages.tool_exec import run_in_repo, shlex_quote
from abt.packages.tool_output import ok_if_silent
from langchain_core.tools import tool

from ._common import failed

_MAX_TITLE = 256
_MAX_BODY = 65_000


def _too_long(name: str, value: str, limit: int) -> str | None:
    if len(value) <= limit:
        return None
    return f"[ERROR] {name} is {len(value)} characters; GitHub accepts at most {limit}. Shorten it."


def _text_error(title: str, body: str) -> str | None:
    return _too_long("title", title, _MAX_TITLE) or _too_long("body", body, _MAX_BODY)


def _update(repo_name: str, noun: Literal["pr", "issue"], number: int, title: str, body: str, state: str) -> str:
    """Edit title/body, then change state: ``gh`` has separate commands for the two."""
    if err := _text_error(title, body):
        return err
    if not (title.strip() or body.strip() or state != "unchanged"):
        return "[ERROR] Nothing to update: pass a title, a body or a state."
    done = []
    if title.strip() or body.strip():
        parts = [f"gh {noun} edit {number}"]
        if title.strip():
            parts.append(f"--title {shlex_quote(title)}")
        if body.strip():
            parts.append(f"--body {shlex_quote(body)}")
        out = run_in_repo(repo_name, " ".join(parts), log_prefix=f"gh_{noun}_update")
        if failed(out):
            return out
        done.append("edited")
    if state != "unchanged":
        verb, past = {"open": ("reopen", "reopened"), "closed": ("close", "closed")}[state]
        out = run_in_repo(repo_name, f"gh {noun} {verb} {number}", log_prefix=f"gh_{noun}_update")
        if failed(out):
            return f"{out}\n(already done before this failed: {', '.join(done) or 'nothing'})"
        done.append(past)
    label = "PR" if noun == "pr" else "issue"
    return f"Updated {label} #{number}: {', '.join(done)}."


@tool(parse_docstring=True)
def gh_pr_create(
    repo_name: str, title: str, body: str = "", base: str = "", head: str = "", draft: bool = False
) -> str:
    """Open a pull request from a branch that is already pushed. Returns the URL of the new pull request.

    Push the branch first with git_push: gh cannot open a pull request for a branch that exists only locally.
    Write the title as a short summary of the change and the body as what changed and why.

    Args:
        repo_name: The repo_name value returned by git_clone.
        title: Pull request title, at most 256 characters.
        body: Description in Markdown, at most 65000 characters.
        base: Branch to merge into. Empty for the repository's default branch.
        head: Branch with the changes. Empty for the branch currently checked out in the clone.
        draft: Open it as a draft, not yet ready for review.
    """
    if not title.strip():
        return "[ERROR] title is required."
    if err := _text_error(title, body):
        return err
    parts = ["gh pr create", f"--title {shlex_quote(title)}", f"--body {shlex_quote(body)}"]
    if base.strip():
        parts.append(f"--base {shlex_quote(base.strip())}")
    if head.strip():
        parts.append(f"--head {shlex_quote(head.strip())}")
    if draft:
        parts.append("--draft")
    return run_in_repo(repo_name, " ".join(parts), log_prefix="gh_pr_create")


@tool(parse_docstring=True)
def gh_pr_merge(repo_name: str, number: int, method: Literal["merge", "squash", "rebase"] = "squash") -> str:
    """Merge a pull request. This changes the base branch and cannot be undone by this tool.

    Check gh_pr_checks and gh_pr_view first: merge only a pull request that is approved and green, and only
    when the user asked for the merge. Repositories with a merge queue or required checks may accept the
    request and merge later, or refuse with the reason.

    Args:
        repo_name: The repo_name value returned by git_clone.
        number: Pull request number.
        method: merge for a merge commit, squash to combine the commits into one, rebase to replay them.
    """
    return ok_if_silent(
        run_in_repo(repo_name, f"gh pr merge {number} --{method}", log_prefix="gh_pr_merge"),
        # "Requested", not "Merged": with a merge queue the command exits 0 before the merge happens.
        f"Requested {method} merge of PR #{number}.",
    )


@tool(parse_docstring=True)
def gh_pr_review(
    repo_name: str,
    number: int,
    event: Literal["comment", "approve", "request-changes"] = "comment",
    body: str = "",
) -> str:
    """Submit a review on a pull request: approve it, request changes, or leave a review comment.

    Approve or request changes only when the user asked for that verdict. A comment and a request for changes
    need a body that says what is wrong or what to look at; an approval may omit it. To reply in the
    conversation without a verdict, use gh_comment.

    Args:
        repo_name: The repo_name value returned by git_clone.
        number: Pull request number.
        event: comment for feedback without a verdict, approve, or request-changes.
        body: The review text in Markdown, at most 65000 characters. Required for comment and request-changes.
    """
    if event != "approve" and not body.strip():
        return f"[ERROR] A {event} review needs a body that says what to change or look at."
    if err := _too_long("body", body, _MAX_BODY):
        return err
    parts = [f"gh pr review {number}", f"--{event}"]
    if body.strip():
        parts.append(f"--body {shlex_quote(body)}")
    return ok_if_silent(
        run_in_repo(repo_name, " ".join(parts), log_prefix="gh_pr_review"),
        f"Submitted {event} review on PR #{number}.",
    )


@tool(parse_docstring=True)
def gh_pr_update(
    repo_name: str,
    number: int,
    title: str = "",
    body: str = "",
    state: Literal["unchanged", "open", "closed"] = "unchanged",
) -> str:
    """Change a pull request's title or description, or close or reopen it. Closing does not merge.

    Only the fields you pass change. A body replaces the whole description: read it with gh_pr_view first and
    send the complete new text. A merged pull request cannot be reopened.

    Args:
        repo_name: The repo_name value returned by git_clone.
        number: Pull request number.
        title: New title, at most 256 characters. Empty to keep the current one.
        body: New description in Markdown, at most 65000 characters. Empty to keep the current one.
        state: closed to close without merging, open to reopen, unchanged to leave it.
    """
    return _update(repo_name, "pr", number, title, body, state)


@tool(parse_docstring=True)
def gh_issue_update(
    repo_name: str,
    number: int,
    title: str = "",
    body: str = "",
    state: Literal["unchanged", "open", "closed"] = "unchanged",
) -> str:
    """Change an issue's title or description, or close or reopen it.

    Only the fields you pass change. A body replaces the whole description: read it with gh_issue_view first
    and send the complete new text.

    Args:
        repo_name: The repo_name value returned by git_clone.
        number: Issue number.
        title: New title, at most 256 characters. Empty to keep the current one.
        body: New description in Markdown, at most 65000 characters. Empty to keep the current one.
        state: closed to close it, open to reopen it, unchanged to leave it.
    """
    return _update(repo_name, "issue", number, title, body, state)


@tool(parse_docstring=True)
def gh_comment(repo_name: str, kind: Literal["pr", "issue"], number: int, body: str) -> str:
    """Post a comment on a pull request or an issue. Everyone watching the thread is notified.

    Post only what the user asked for, in their voice. For a review verdict on a pull request use
    gh_pr_review instead.

    Args:
        repo_name: The repo_name value returned by git_clone.
        kind: pr for a pull request, issue for an issue.
        number: Pull request or issue number.
        body: The comment in Markdown, at most 65000 characters.
    """
    if not body.strip():
        return "[ERROR] body is required."
    if err := _too_long("body", body, _MAX_BODY):
        return err
    return ok_if_silent(
        run_in_repo(repo_name, f"gh {kind} comment {number} --body {shlex_quote(body)}", log_prefix="gh_comment"),
        f"Commented on {'PR' if kind == 'pr' else 'issue'} #{number}.",
    )


__all__ = ["gh_comment", "gh_issue_update", "gh_pr_create", "gh_pr_merge", "gh_pr_review", "gh_pr_update"]
