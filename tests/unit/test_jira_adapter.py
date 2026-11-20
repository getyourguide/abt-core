"""``abt.adapters.jira``: the ``jira_issue`` source and the ``jira`` exposure, against a fake Jira SDK."""

from __future__ import annotations

import sys
import types

import pytest

from abt.adapters.jira import jira_dispatcher, jira_issue_provider
from abt.core.orchestrator import RunResult

# ---------------------------------------------------------------------------
# Fake Jira SDK helpers
# ---------------------------------------------------------------------------


def _make_obj(**kwargs):
    """Build a simple namespace object from kwargs."""
    return types.SimpleNamespace(**kwargs)


def _fake_issue(key: str = "MOCK-11771", *, include_comments: bool = True):
    comments = []
    if include_comments:
        comments = [
            _make_obj(
                author=_make_obj(displayName="John Doe"),
                created="2025-03-20T14:30:00.000+0000",
                body="Investigating the root cause now.",
            ),
            _make_obj(
                author=_make_obj(displayName="Jane Doe"),
                created="2025-03-21T09:15:00.000+0000",
                body="Found it -- the connection pool was exhausted.",
            ),
        ]

    return _make_obj(
        key=key,
        fields=_make_obj(
            summary="Fix data pipeline timeout",
            status=_make_obj(name="Open"),
            priority=_make_obj(name="High"),
            assignee=_make_obj(displayName="John Doe"),
            reporter=_make_obj(displayName="Jane Doe"),
            description="The workflow times out after 30 minutes.",
            created="2025-01-15T10:00:00.000+0000",
            updated="2025-03-20T14:30:00.000+0000",
            labels=["mock-team-b", "incident"],
            components=[_make_obj(name="ETL")],
            comment=_make_obj(comments=comments),
        ),
    )


class _FakeJIRA:
    def __init__(self, *, server: str, basic_auth: tuple) -> None:
        self.server = server
        self.basic_auth = basic_auth
        self.comments_added: list[tuple[str, str]] = []
        self.transitions_called: list[tuple[str, str]] = []

    def issue(self, key: str):
        return _fake_issue(key)

    def add_comment(self, issue_key: str, body: str) -> None:
        self.comments_added.append((issue_key, body))

    def transitions(self, issue_key: str) -> list[dict]:
        return [
            {"id": "11", "name": "To Do"},
            {"id": "21", "name": "In Progress"},
            {"id": "31", "name": "Done"},
        ]

    def transition_issue(self, issue_key: str, transition_id: str) -> None:
        self.transitions_called.append((issue_key, transition_id))


def _install_fake_jira(monkeypatch) -> list[_FakeJIRA]:
    created: list[_FakeJIRA] = []
    module = types.ModuleType("jira")

    class _JIRA:
        def __init__(self, *, server: str, basic_auth: tuple, timeout: float) -> None:
            instance = _FakeJIRA(server=server, basic_auth=basic_auth)
            created.append(instance)
            self._impl = instance

        def issue(self, key: str):
            return self._impl.issue(key)

        def add_comment(self, issue_key: str, body: str) -> None:
            self._impl.add_comment(issue_key, body)

        def transitions(self, issue_key: str) -> list[dict]:
            return self._impl.transitions(issue_key)

        def transition_issue(self, issue_key: str, transition_id: str) -> None:
            self._impl.transition_issue(issue_key, transition_id)

    module.JIRA = _JIRA
    monkeypatch.setitem(sys.modules, "jira", module)
    return created


_CREDS = {"server": "https://example.atlassian.net", "email": "user@example.com", "api_token": "token123"}


# ---------------------------------------------------------------------------
# Source provider tests
# ---------------------------------------------------------------------------


def test_jira_issue_provider_fetches_and_formats(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials=_CREDS,
        config={"issue_key": "MOCK-11771"},
    )
    assert "# MOCK-11771: Fix data pipeline timeout" in got


def test_jira_issue_provider_accepts_url_username_style(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials={
            "url": "https://example.atlassian.net",
            "username": "user@example.com",
            "api_token": "token123",
        },
        config={"issue_key": "MOCK-11771"},
    )
    assert "# MOCK-11771: Fix data pipeline timeout" in got
    assert "**Status:** Open" in got
    assert "**Priority:** High" in got
    assert "John Doe" in got
    assert "## Description" in got
    assert "workflow times out" in got


def test_jira_issue_provider_strips_wiki_suffix_from_shared_url(monkeypatch) -> None:
    """credentials.atlassian.url is shared with Confluence; Jira's client 404s on the /wiki base."""
    created = _install_fake_jira(monkeypatch)
    jira_issue_provider(
        credentials={
            "url": "https://example.atlassian.net/wiki",
            "username": "user@example.com",
            "api_token": "token123",
        },
        config={"issue_key": "MOCK-11771"},
    )
    assert created[0].server == "https://example.atlassian.net"


def test_jira_issue_provider_without_comments(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials=_CREDS,
        config={"issue_key": "MOCK-11771", "include_comments": False},
    )
    assert "## Comments" not in got


def test_jira_issue_provider_with_comments(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials=_CREDS,
        config={"issue_key": "MOCK-11771", "include_comments": True, "max_comments": 10},
    )
    assert "## Comments" in got
    assert "John Doe" in got
    assert "Investigating the root cause now." in got
    assert "Found it" in got


def test_jira_issue_provider_with_comments_respects_max(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials=_CREDS,
        config={"issue_key": "MOCK-11771", "include_comments": True, "max_comments": 1},
    )
    assert "## Comments" in got
    # With max_comments=1, only the final comment from the fixture should appear.
    assert "Found it" in got
    assert "Investigating the root cause now." not in got


def test_jira_issue_provider_empty_key_returns_empty(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials=_CREDS,
        config={"issue_key": ""},
    )
    assert got == ""


def test_jira_issue_provider_labels_and_components(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    got = jira_issue_provider(
        credentials=_CREDS,
        config={"issue_key": "MOCK-11771"},
    )
    assert "mock-team-b" in got
    assert "ETL" in got


# ---------------------------------------------------------------------------
# Exposure dispatcher tests
# ---------------------------------------------------------------------------


def test_jira_dispatcher_posts_comment(monkeypatch) -> None:
    created = _install_fake_jira(monkeypatch)
    res = RunResult(ok=True, text="Agent analysis complete.")
    jira_dispatcher(
        result=res,
        config={"issue_key": "MOCK-11771"},
        credentials=_CREDS,
    )
    assert len(created[0].comments_added) == 1
    assert created[0].comments_added[0][0] == "MOCK-11771"
    assert "Agent analysis complete." in created[0].comments_added[0][1]


def test_jira_dispatcher_no_transition_when_omitted(monkeypatch) -> None:
    created = _install_fake_jira(monkeypatch)
    jira_dispatcher(
        result=RunResult(ok=True, text="done"),
        config={"issue_key": "MOCK-11771"},
        credentials=_CREDS,
    )
    assert created[0].transitions_called == []


def test_jira_dispatcher_transitions_status(monkeypatch) -> None:
    created = _install_fake_jira(monkeypatch)
    jira_dispatcher(
        result=RunResult(ok=True, text="done"),
        config={"issue_key": "MOCK-11771", "transition": "In Progress"},
        credentials=_CREDS,
    )
    assert len(created[0].transitions_called) == 1
    issue_key, transition_id = created[0].transitions_called[0]
    assert issue_key == "MOCK-11771"
    assert transition_id == "21"  # "In Progress" maps to id "21" in the fake client


def test_jira_dispatcher_transition_case_insensitive(monkeypatch) -> None:
    created = _install_fake_jira(monkeypatch)
    jira_dispatcher(
        result=RunResult(ok=True, text="done"),
        config={"issue_key": "MOCK-11771", "transition": "in progress"},
        credentials=_CREDS,
    )
    assert created[0].transitions_called[0][1] == "21"


def test_jira_dispatcher_unknown_transition_raises(monkeypatch) -> None:
    created = _install_fake_jira(monkeypatch)
    with pytest.raises(ValueError, match="not found"):
        jira_dispatcher(
            result=RunResult(ok=True, text="done"),
            config={"issue_key": "MOCK-11771", "transition": "Nonexistent Status"},
            credentials=_CREDS,
        )
    assert created[0].comments_added == []


def test_jira_dispatcher_missing_issue_key_raises(monkeypatch) -> None:
    _install_fake_jira(monkeypatch)
    with pytest.raises(ValueError, match="issue_key"):
        jira_dispatcher(
            result=RunResult(ok=True, text="done"),
            config={},
            credentials=_CREDS,
        )
