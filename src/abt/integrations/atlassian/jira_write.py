"""Jira write operations — single choke point for agent tools."""

from __future__ import annotations

from typing import Any

from abt.integrations.atlassian.client import jira_client
from abt.integrations.atlassian.search import _is_jira_project_key, _raise_atlassian_error, extract_jira_issue_key


def _clean_labels(labels: list[str] | None, *, context: str) -> list[str]:
    """Normalise and validate Jira labels.

    Jira rejects labels containing whitespace with an opaque 400, so catch it here where the
    message can name the offending label.
    """
    if not labels:
        return []
    cleaned: list[str] = []
    for label in labels:
        value = label.strip()
        if not value:
            continue
        if any(c.isspace() for c in value):
            raise ValueError(f"{context}: label {label!r} must not contain whitespace; Jira rejects it.")
        cleaned.append(value)
    return cleaned


def add_jira_comment(
    *,
    issue_key: str,
    body: str,
    credentials: dict[str, str] | None = None,
) -> str:
    """Add a comment to a Jira issue.

    ``body`` is Jira **wiki markup**, not ADF and not Markdown — the SDK talks REST v2. That means
    ``[~accountid:5f8…]`` for a user mention (which does notify), ``h3.`` for a heading, ``*bold*``,
    and ``{code}…{code}`` for a block. A Markdown ``[label](url)`` renders as literal text.
    """
    key = extract_jira_issue_key(issue_key)
    text = body.strip()
    if not text:
        raise ValueError("body must not be empty.")

    client, _url = jira_client(credentials, context="jira_add_comment")
    try:
        client.add_comment(key, text)
    except Exception as exc:
        _raise_atlassian_error("jira_add_comment", exc)
    return f"Comment added to {key}."


def create_jira_issue(
    *,
    project: str,
    summary: str,
    description: str = "",
    issue_type: str = "Task",
    labels: list[str] | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Create a Jira issue and return its key and browse URL.

    ``issue_type`` is the project's issue-type **name** as it appears in Jira ("Task", "Bug",
    "PII Data Access Request"); the SDK resolves the name to an id. A name the project does not
    define fails with a 400 naming the field.

    ``description`` is wiki markup — see :func:`add_jira_comment`.
    """
    key = project.strip()
    title = summary.strip()
    kind = issue_type.strip()
    if not key:
        raise ValueError("project must not be empty.")
    if not _is_jira_project_key(key):
        raise ValueError(f"Invalid Jira project key {key!r}; expected format like ENG or DA")
    if not title:
        raise ValueError("summary must not be empty.")
    if not kind:
        raise ValueError("issue_type must not be empty.")
    clean_labels = _clean_labels(labels, context="jira_create_issue")

    fields: dict[str, Any] = {
        "project": {"key": key},
        "summary": title,
        "issuetype": {"name": kind},
    }
    body = description.strip()
    if body:
        fields["description"] = body
    if clean_labels:
        fields["labels"] = clean_labels

    client, url = jira_client(credentials, context="jira_create_issue")
    try:
        issue = client.create_issue(fields=fields)
    except Exception as exc:
        _raise_atlassian_error("jira_create_issue", exc)
    return f"Created {issue.key}: {url.rstrip('/')}/browse/{issue.key}"


def edit_jira_issue(
    *,
    issue_key: str,
    summary: str | None = None,
    description: str | None = None,
    labels: list[str] | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Update fields on an existing Jira issue.

    Only the fields you pass are sent; ``None`` leaves a field untouched. ``labels`` **replaces**
    the existing list rather than appending to it — read the issue first if you need to merge.

    Does not transition status: that is the ``jira`` exposure's ``config.transition``.
    """
    key = extract_jira_issue_key(issue_key)

    fields: dict[str, Any] = {}
    if summary is not None:
        title = summary.strip()
        if not title:
            raise ValueError("summary must not be empty when provided.")
        fields["summary"] = title
    if description is not None:
        fields["description"] = description.strip()
    if labels is not None:
        fields["labels"] = _clean_labels(labels, context="jira_edit_issue")
    if not fields:
        raise ValueError("edit_jira_issue: pass at least one of summary, description or labels.")

    client, _url = jira_client(credentials, context="jira_edit_issue")
    try:
        issue = client.issue(key)
        issue.update(fields=fields)
    except Exception as exc:
        _raise_atlassian_error("jira_edit_issue", exc)
    return f"Updated {key}: {', '.join(sorted(fields))}."
