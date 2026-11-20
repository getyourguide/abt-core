"""GitHub REST API adapter.

Source provider (github_pr) and exposure dispatcher (github_pr_comment) added for PR workflows.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

from abt.adapters.github.client import (
    _DEFAULT_TIMEOUT,
    _GITHUB_API,
    _github_headers,
    _github_owner_repo_segments,
    fetch_github_directory,
    fetch_github_file,
    get_github_token,
    github_credentials_configured,
)
from abt.contracts.types import RunResult
from abt.exposures.dispatcher import build_exposure_payload
from abt.exposures.dispatcher import exposure_dispatcher as _exposure_dispatcher
from abt.infra.http_redirect import urlopen_same_origin_headers
from abt.sources.registry import source_provider as _source_provider
from abt.sources.registry import source_thread_key as _source_thread_key


def _github_request(
    method: str, url: str, token: str, body: dict[str, Any] | None = None, *, timeout: float = _DEFAULT_TIMEOUT
) -> Any:
    headers = _github_headers(token)
    data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen_same_origin_headers(req, timeout=timeout) as resp:
            raw = resp.read()
    except HTTPError as exc:
        raise RuntimeError(f"GitHub API error (HTTP {exc.code}) for {url}") from exc
    except URLError as exc:
        raise RuntimeError(f"GitHub request failed: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"GitHub API returned non-JSON response for {url}") from exc


def _github_request_paginated(
    url: str, token: str, *, per_page: int = 100, max_pages: int = 10, timeout: float = _DEFAULT_TIMEOUT
) -> list[Any]:
    """Fetch all pages of a list endpoint (up to max_pages)."""
    results: list[Any] = []
    separator = "&" if "?" in url else "?"
    for page_num in range(1, max_pages + 1):
        page_url = f"{url}{separator}per_page={per_page}&page={page_num}"
        page = _github_request("GET", page_url, token, timeout=timeout)
        if not isinstance(page, list):
            break
        results.extend(page)
        if len(page) < per_page:
            break
    return results


def _parse_repo_and_pr(config: dict[str, Any]) -> tuple[str, str, int]:
    """Extract owner, repo, pr_number from config. Validates repo segments."""
    repo = str(config.get("repo") or "").strip()
    if not repo:
        raise ValueError("GitHub adapter requires config.repo as 'owner/name'")
    owner, name = _github_owner_repo_segments(repo)
    raw_pr = config.get("pr_number")
    if raw_pr is None or (isinstance(raw_pr, str) and not raw_pr.strip()):
        raise ValueError("GitHub adapter requires config.pr_number")
    try:
        pr_number = int(raw_pr)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"GitHub adapter requires config.pr_number as integer, got {raw_pr!r}") from exc
    return owner, name, pr_number


def _render_pr_markdown(pr: dict[str, Any], *, include_files: bool, include_comments: bool, max_comments: int) -> str:
    title = pr.get("title", "")
    body = pr.get("body", "") or ""
    state = pr.get("state", "")
    user = (pr.get("user") or {}).get("login", "")
    head_ref = (pr.get("head") or {}).get("ref", "")
    base_ref = (pr.get("base") or {}).get("ref", "")
    created = str(pr.get("created_at", ""))[:10]
    updated = str(pr.get("updated_at", ""))[:10]
    number = pr.get("number", "")
    labels = ", ".join(lb.get("name", "") for lb in (pr.get("labels") or []))
    reviewers = ", ".join(r.get("login", "") for r in (pr.get("requested_reviewers") or []))

    lines: list[str] = [
        f"# PR #{number}: {title}",
        f"**State:** {state} | **Author:** {user} | **Created:** {created} | **Updated:** {updated}",
        f"**Branch:** {head_ref} → {base_ref}",
    ]
    if labels:
        lines.append(f"**Labels:** {labels}")
    if reviewers:
        lines.append(f"**Reviewers:** {reviewers}")
    lines.append("")
    lines.append("## Description")
    lines.append(body if body.strip() else "_No description provided._")

    if include_files:
        files = pr.get("_files", [])
        if files:
            lines.append("")
            lines.append("## Changed Files")
            for f in files:
                status = f.get("status", "")
                filename = f.get("filename", "")
                additions = f.get("additions", 0)
                deletions = f.get("deletions", 0)
                lines.append(f"- `{filename}` ({status}, +{additions}/-{deletions})")

    if include_comments:
        comments = pr.get("_comments", [])
        if comments:
            recent = comments[-max_comments:]
            lines.append("")
            lines.append("## Comments")
            for c in recent:
                author = (c.get("user") or {}).get("login", "unknown")
                created_at = str(c.get("created_at", ""))[:16].replace("T", " ")
                c_body = str(c.get("body", "") or "").strip()
                lines.append(f"[{author} @ {created_at}] {c_body}")

    return "\n".join(lines)


@_source_thread_key("github_pr")
def github_pr_thread_key(
    *,
    credentials: dict[str, Any],
    config: dict[str, Any],
) -> str | None:
    repo = str(config.get("repo") or "").strip()
    raw_pr = config.get("pr_number")
    if not repo or "/" not in repo or raw_pr is None:
        return None
    if isinstance(raw_pr, str) and not raw_pr.strip():
        return None
    try:
        pr_number = int(raw_pr)
    except (TypeError, ValueError):
        return None
    return f"github:{repo}#{pr_number}"


def _resolve_token(credentials: dict[str, str]) -> str:
    """Resolve token from credentials dict or GITHUB_TOKEN env."""
    token = get_github_token(token_override=credentials.get("token"))
    if not token:
        raise ValueError("GitHub adapter requires credentials.github.token in profiles.yaml or GITHUB_TOKEN env var")
    return token


@_source_provider("github_pr")
def github_pr_provider(
    *,
    credentials: dict[str, str],
    config: dict[str, Any],
) -> str:
    """Fetch GitHub PR metadata and return structured markdown."""
    token = _resolve_token(credentials)

    owner, name, pr_number = _parse_repo_and_pr(config)
    include_files = bool(config.get("include_files", False))
    include_comments = bool(config.get("include_comments", False))
    raw_max = config.get("max_comments", 30)
    try:
        max_comments = int(raw_max)
    except (TypeError, ValueError):
        max_comments = 30
    max_comments = max(1, min(max_comments, 200))

    pr_url = f"{_GITHUB_API}/repos/{owner}/{name}/pulls/{pr_number}"
    pr = _github_request("GET", pr_url, token)

    if include_files:
        files_url = f"{pr_url}/files"
        pr["_files"] = _github_request_paginated(files_url, token)

    if include_comments:
        comments_url = f"{_GITHUB_API}/repos/{owner}/{name}/issues/{pr_number}/comments"
        pr["_comments"] = _github_request_paginated(comments_url, token)

    return _render_pr_markdown(
        pr, include_files=include_files, include_comments=include_comments, max_comments=max_comments
    )


@_exposure_dispatcher("github_pr_comment")
def github_pr_comment_dispatcher(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    """Post agent result as a comment on a GitHub PR."""
    token = _resolve_token(credentials)

    owner, name, pr_number = _parse_repo_and_pr(config)
    comment_text = build_exposure_payload(result)
    url = f"{_GITHUB_API}/repos/{owner}/{name}/issues/{pr_number}/comments"
    _github_request("POST", url, token, {"body": comment_text})


__all__ = [
    "fetch_github_directory",
    "fetch_github_file",
    "get_github_token",
    "github_credentials_configured",
    "github_pr_comment_dispatcher",
    "github_pr_provider",
    "github_pr_thread_key",
]
