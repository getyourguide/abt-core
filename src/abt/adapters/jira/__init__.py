"""Jira source provider and exposure dispatcher."""

from __future__ import annotations

from typing import Any

from abt.contracts.credentials import atlassian_triple_complete
from abt.core.orchestrator import RunResult
from abt.exposures.dispatcher import build_exposure_payload
from abt.exposures.dispatcher import exposure_dispatcher as _exposure_dispatcher
from abt.integrations.atlassian.client import jira_client
from abt.sources.registry import source_provider as _source_provider
from abt.sources.registry import source_thread_key as _source_thread_key


def _render_issue_markdown(issue: Any, *, include_comments: bool, max_comments: int) -> str:
    fields = issue.fields
    summary = str(getattr(fields, "summary", "") or "").strip()
    status = str(getattr(getattr(fields, "status", None), "name", "") or "").strip()
    priority = str(getattr(getattr(fields, "priority", None), "name", "") or "").strip()
    assignee_obj = getattr(fields, "assignee", None)
    assignee = str(getattr(assignee_obj, "displayName", "") or "").strip() if assignee_obj else "Unassigned"
    reporter_obj = getattr(fields, "reporter", None)
    reporter = str(getattr(reporter_obj, "displayName", "") or "").strip() if reporter_obj else "Unknown"
    description = str(getattr(fields, "description", "") or "").strip()
    created = str(getattr(fields, "created", "") or "")[:10]
    updated = str(getattr(fields, "updated", "") or "")[:10]

    labels = getattr(fields, "labels", []) or []
    label_str = ", ".join(str(lb) for lb in labels) if labels else ""

    components = getattr(fields, "components", []) or []
    component_str = ", ".join(str(getattr(c, "name", c)) for c in components) if components else ""

    lines: list[str] = [
        f"# {issue.key}: {summary}",
        f"**Status:** {status} | **Priority:** {priority} | **Assignee:** {assignee}",
        f"**Reporter:** {reporter} | **Created:** {created} | **Updated:** {updated}",
    ]
    if label_str:
        lines.append(f"**Labels:** {label_str}")
    if component_str:
        lines.append(f"**Components:** {component_str}")

    lines.append("")
    lines.append("## Description")
    lines.append(description if description else "_No description provided._")

    if include_comments:
        comments = getattr(getattr(fields, "comment", None), "comments", []) or []
        if comments:
            recent = list(comments)[-max_comments:]
            lines.append("")
            lines.append("## Comments")
            for c in recent:
                author = str(getattr(getattr(c, "author", None), "displayName", "") or "unknown").strip()
                created_at = str(getattr(c, "created", "") or "")[:16].replace("T", " ")
                body = str(getattr(c, "body", "") or "").strip()
                lines.append(f"[{author} @ {created_at}] {body}")

    return "\n".join(lines)


@_source_thread_key("jira_issue")
def jira_issue_thread_key(
    *,
    credentials: dict[str, Any],
    config: dict[str, Any],
) -> str | None:
    """Return ``jira:{issue_key}`` or ``None`` when issue_key is missing."""
    issue_key = str(config.get("issue_key", "") or "").strip()
    return f"jira:{issue_key}" if issue_key else None


@_source_provider("jira_issue")
def jira_issue_provider(
    *,
    credentials: dict[str, str],
    config: dict[str, Any],
) -> str:
    """Fetch a Jira issue and return structured markdown."""
    if not atlassian_triple_complete(credentials):
        raise ValueError(
            "Jira source provider requires credentials.atlassian: url (or server), username (or email), and api_token"
        )
    issue_key = str(config.get("issue_key", "") or "").strip()
    if not issue_key:
        return ""

    include_comments = bool(config.get("include_comments", False))
    raw_max = config.get("max_comments", 50)
    try:
        max_comments = int(raw_max)
    except (TypeError, ValueError):
        max_comments = 50
    max_comments = max(1, min(max_comments, 500))

    client, _url = jira_client(credentials, context="jira_issue source")
    issue = client.issue(issue_key)
    return _render_issue_markdown(issue, include_comments=include_comments, max_comments=max_comments)


@_exposure_dispatcher("jira")
def jira_dispatcher(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    """Add a comment to a Jira issue and optionally transition its status."""
    if not atlassian_triple_complete(credentials):
        raise ValueError(
            "Jira dispatcher requires credentials.atlassian: url (or server), username (or email), and api_token"
        )
    issue_key = str(config.get("issue_key", "") or "").strip()
    if not issue_key:
        raise ValueError("Jira dispatcher requires config.issue_key")

    comment_text = build_exposure_payload(result)
    transition_name = str(config.get("transition", "") or "").strip()

    client, _url = jira_client(credentials, context="jira dispatcher")

    transition_id: str | None = None
    if transition_name:
        available = client.transitions(issue_key)
        match = next(
            (t for t in available if str(t.get("name", "")).strip().lower() == transition_name.lower()),
            None,
        )
        if match is None:
            available_names = [str(t.get("name", "")) for t in available]
            raise ValueError(
                f"Jira transition {transition_name!r} not found for issue {issue_key!r}. Available: {available_names}"
            )
        transition_id = str(match["id"])

    client.add_comment(issue_key, comment_text)

    if transition_id is not None:
        client.transition_issue(issue_key, transition_id)


__all__ = ["jira_dispatcher", "jira_issue_provider", "jira_issue_thread_key"]
