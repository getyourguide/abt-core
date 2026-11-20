"""Tests for ``abt.integrations.atlassian.jira_write``.

Deliberately in ``tests/unit/`` rather than ``packages/abt-atlassian-tools/tests/``: only
``tests/unit/``, ``packages/abt-databricks-tools/tests/``, ``tests/context/`` and
``tests/integration`` are wired into ``.github/workflows/tests.yml``, so a test under the
atlassian package path never runs in CI.

``from jira import JIRA`` happens inside ``jira_client``, so the SDK is stubbed via
``patch.dict(sys.modules, ...)`` and credentials are injected explicitly to avoid
``get_profile()``.
"""

from __future__ import annotations

import sys
import types
from typing import Any
from unittest.mock import patch

import pytest

from abt.integrations._resilience import IntegrationError
from abt.integrations.atlassian.jira_write import (
    add_jira_comment,
    create_jira_issue,
    edit_jira_issue,
)

_CREDS = {
    "url": "https://org.atlassian.net",
    "username": "you@company.com",
    "api_token": "token",
}


class _FakeIssue:
    def __init__(self, key: str = "ENG-1") -> None:
        self.key = key
        self.updated: dict[str, Any] | None = None

    def update(self, fields: dict[str, Any]) -> None:
        self.updated = fields


class _FakeJira:
    """Records calls; raises ``boom`` instead if one is supplied."""

    last: _FakeJira | None = None

    def __init__(self, **_kw: object) -> None:
        self.created: dict[str, Any] | None = None
        self.comments: list[tuple[str, str]] = []
        self.issue_obj = _FakeIssue()
        _FakeJira.last = self

    def create_issue(self, fields: dict[str, Any]) -> _FakeIssue:
        self.created = fields
        return _FakeIssue("ENG-42")

    def add_comment(self, key: str, body: str) -> None:
        self.comments.append((key, body))

    def issue(self, _key: str) -> _FakeIssue:
        return self.issue_obj


def _jira_module(cls: type = _FakeJira) -> types.ModuleType:
    mod = types.ModuleType("jira")
    mod.JIRA = cls  # type: ignore[attr-defined]
    return mod


def _with_jira(cls: type = _FakeJira) -> Any:
    return patch.dict(sys.modules, {"jira": _jira_module(cls)})


# --------------------------------------------------------------------------- create


def test_create_issue_builds_fields_and_returns_browse_url() -> None:
    with _with_jira():
        out = create_jira_issue(
            project="ENG",
            summary="Grant access",
            description="h3. Why\nbecause",
            issue_type="PII Data Access Request",
            labels=["TEAM-A", " access "],
            credentials=_CREDS,
        )
    assert out == "Created ENG-42: https://org.atlassian.net/browse/ENG-42"
    assert _FakeJira.last is not None
    assert _FakeJira.last.created == {
        "project": {"key": "ENG"},
        "summary": "Grant access",
        "issuetype": {"name": "PII Data Access Request"},
        "description": "h3. Why\nbecause",
        "labels": ["TEAM-A", "access"],
    }


def test_create_issue_omits_empty_optional_fields() -> None:
    with _with_jira():
        create_jira_issue(project="ENG", summary="Terse", credentials=_CREDS)
    assert _FakeJira.last is not None
    assert _FakeJira.last.created is not None
    assert "description" not in _FakeJira.last.created
    assert "labels" not in _FakeJira.last.created
    assert _FakeJira.last.created["issuetype"] == {"name": "Task"}


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"project": "  ", "summary": "s"}, "project must not be empty"),
        ({"project": "eng", "summary": "s"}, "Invalid Jira project key"),
        ({"project": "ENG) OR x", "summary": "s"}, "Invalid Jira project key"),
        ({"project": "ENG", "summary": "  "}, "summary must not be empty"),
        ({"project": "ENG", "summary": "s", "issue_type": " "}, "issue_type must not be empty"),
    ],
)
def test_create_issue_rejects_bad_input(kwargs: dict[str, Any], match: str) -> None:
    with _with_jira(), pytest.raises(ValueError, match=match):
        create_jira_issue(credentials=_CREDS, **kwargs)


def test_create_issue_rejects_label_with_whitespace() -> None:
    with _with_jira(), pytest.raises(ValueError, match="must not contain whitespace"):
        create_jira_issue(project="ENG", summary="s", labels=["two words"], credentials=_CREDS)


# --------------------------------------------------------------------------- edit


def test_edit_issue_sends_only_provided_fields() -> None:
    with _with_jira():
        out = edit_jira_issue(issue_key="ENG-1", summary="New title", credentials=_CREDS)
    assert out == "Updated ENG-1: summary."
    assert _FakeJira.last is not None
    assert _FakeJira.last.issue_obj.updated == {"summary": "New title"}


def test_edit_issue_labels_replace_and_empty_list_clears() -> None:
    with _with_jira():
        edit_jira_issue(issue_key="ENG-1", labels=[], credentials=_CREDS)
    assert _FakeJira.last is not None
    assert _FakeJira.last.issue_obj.updated == {"labels": []}


def test_edit_issue_requires_at_least_one_field() -> None:
    with _with_jira(), pytest.raises(ValueError, match="at least one of summary"):
        edit_jira_issue(issue_key="ENG-1", credentials=_CREDS)


def test_edit_issue_rejects_empty_issue_key() -> None:
    with _with_jira(), pytest.raises(ValueError, match="issue_key must not be empty"):
        edit_jira_issue(issue_key="  ", summary="x", credentials=_CREDS)


# --------------------------------------------------------------------------- comment


def test_add_comment_strips_and_delegates() -> None:
    with _with_jira():
        out = add_jira_comment(issue_key=" ENG-1 ", body="  hello  ", credentials=_CREDS)
    assert out == "Comment added to ENG-1."
    assert _FakeJira.last is not None
    assert _FakeJira.last.comments == [("ENG-1", "hello")]


def test_add_comment_rejects_empty_body() -> None:
    with _with_jira(), pytest.raises(ValueError, match="body must not be empty"):
        add_jira_comment(issue_key="ENG-1", body="   ", credentials=_CREDS)


# --------------------------------------------------------------------------- error mapping


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _HttpFailingJira(_FakeJira):
    status = 503

    def create_issue(self, fields: dict[str, Any]) -> _FakeIssue:
        exc = RuntimeError("service unavailable")
        exc.response = _Response(self.status)  # type: ignore[attr-defined]
        raise exc


class _BareFailingJira(_FakeJira):
    def create_issue(self, fields: dict[str, Any]) -> _FakeIssue:
        raise RuntimeError("kaboom")


def test_http_status_is_mapped_to_a_retryable_error() -> None:
    with _with_jira(_HttpFailingJira), pytest.raises(IntegrationError) as excinfo:
        create_jira_issue(project="ENG", summary="s", credentials=_CREDS)
    assert excinfo.value.retryable is True
    assert "jira_create_issue failed" in str(excinfo.value)


def test_status_less_failure_is_permanent() -> None:
    with _with_jira(_BareFailingJira), pytest.raises(IntegrationError) as excinfo:
        create_jira_issue(project="ENG", summary="s", credentials=_CREDS)
    assert excinfo.value.retryable is False
    assert "kaboom" in str(excinfo.value)
