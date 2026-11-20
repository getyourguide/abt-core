"""Tests for ``abt.retrievers.builtin_providers`` (optional ``ddgs``, ``atlassian``, ``jira``)."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.integrations.atlassian.search import confluence_base_url, strip_html
from abt.retrievers.builtin_providers import (
    ConfluenceSearchRetriever,
    DuckDuckGoWebSearchRetriever,
    JiraSearchRetriever,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def test_strip_html_removes_tags() -> None:
    assert strip_html("<b>hello</b> <i>world</i>") == "hello world"
    assert strip_html("plain") == "plain"
    assert strip_html("  ") == ""


def test_web_search_retriever_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = __import__

    def fake_import(name: str, *args: object, **kwargs: object):
        if name == "ddgs":
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    r = DuckDuckGoWebSearchRetriever()
    with pytest.raises(ImportError, match="web_search retriever"):
        r.retrieve(query="q", config={}, project_root=Path("."), credentials={})


def test_web_search_retriever_no_results() -> None:
    fake_mod = types.ModuleType("ddgs")

    class _Ctx:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def text(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
            return []

    fake_mod.DDGS = lambda: _Ctx()
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "ddgs", fake_mod)
        out = DuckDuckGoWebSearchRetriever().retrieve(
            query="q",
            config={},
            project_root=Path("."),
            credentials={},
        )
    assert "(no web results found)" in out


def test_web_search_retriever_formats_hits() -> None:
    fake_mod = types.ModuleType("ddgs")

    class _Ctx:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def text(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
            return [{"title": "T1", "href": "http://a", "body": "B1"}]

    fake_mod.DDGS = lambda: _Ctx()
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "ddgs", fake_mod)
        out = DuckDuckGoWebSearchRetriever().retrieve(
            query="q",
            config={"max_results": 3},
            project_root=Path("."),
            credentials={},
        )
    assert "## T1" in out and "http://a" in out and "B1" in out


def test_web_search_module_singleton_exists() -> None:
    from abt.retrievers import builtin_providers as bp

    assert bp.web_search_retriever is not None


# ---------------------------------------------------------------------------
# ConfluenceSearchRetriever
# ---------------------------------------------------------------------------


def _fake_atlassian_module(cql_results: list[dict]) -> types.ModuleType:
    """Stub the ``atlassian`` package for Confluence tests."""
    mod = types.ModuleType("atlassian")

    class _FakeConfluence:
        def __init__(self, **_kw: object) -> None:
            pass

        def cql(self, cql: str, limit: int = 25, expand: str = "") -> dict:
            return {"results": cql_results}

    mod.ConfluenceServer = _FakeConfluence
    return mod


def test_confluence_import_error() -> None:
    real_import = __import__

    def _fake(name: str, *a: object, **kw: object) -> object:
        if name == "atlassian":
            raise ImportError("missing")
        return real_import(name, *a, **kw)

    with patch("builtins.__import__", side_effect=_fake):
        out = ConfluenceSearchRetriever().retrieve(
            query="q", config={}, project_root=Path("."), credentials={"url": "https://x.atlassian.net"}
        )
    assert "[ERROR]" in out
    assert "atlassian-python-api" in out


def test_confluence_missing_url() -> None:
    with patch.dict(sys.modules, {"atlassian": _fake_atlassian_module([])}):
        out = ConfluenceSearchRetriever().retrieve(query="q", config={}, project_root=Path("."), credentials={})
    assert "[ERROR]" in out
    assert "url" in out.lower()


def test_confluence_no_results() -> None:
    with patch.dict(sys.modules, {"atlassian": _fake_atlassian_module([])}):
        out = ConfluenceSearchRetriever().retrieve(
            query="q",
            config={},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"},
        )
    assert "no Confluence results found" in out


def test_confluence_formats_results() -> None:
    fake_results = [
        {
            "content": {
                "id": "123",
                "title": "My Page",
                "space": {"key": "ENG"},
                "body": {"view": {"value": "<p>Some content here</p>"}},
            }
        }
    ]
    with patch.dict(sys.modules, {"atlassian": _fake_atlassian_module(fake_results)}):
        out = ConfluenceSearchRetriever().retrieve(
            query="deployment",
            config={"max_results": 3},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"},
        )
    assert "My Page" in out
    assert "ENG" in out
    assert "Some content here" in out


def test_confluence_spaces_filter_in_cql() -> None:
    """Spaces config key must appear in the CQL string sent to the client."""
    captured_cql: list[str] = []

    class _CapturingConfluence:
        def __init__(self, **_kw: object) -> None:
            pass

        def cql(self, cql: str, **_kw: object) -> dict:
            captured_cql.append(cql)
            return {"results": []}

    fake_mod = types.ModuleType("atlassian")
    fake_mod.ConfluenceServer = _CapturingConfluence  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"atlassian": fake_mod}):
        ConfluenceSearchRetriever().retrieve(
            query="pods",
            config={"spaces": "ENG,OPS"},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net"},
        )
    assert captured_cql and "ENG" in captured_cql[0] and "OPS" in captured_cql[0]


def test_confluence_cql_error_returns_message() -> None:
    class _ErrConfluence:
        def __init__(self, **_kw: object) -> None:
            pass

        def cql(self, *_a: object, **_kw: object) -> dict:
            raise RuntimeError("network timeout")

    fake_mod = types.ModuleType("atlassian")
    fake_mod.ConfluenceServer = _ErrConfluence  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"atlassian": fake_mod}):
        out = ConfluenceSearchRetriever().retrieve(
            query="q",
            config={},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net"},
        )
    assert "[ERROR] confluence_search failed" in out


def test_confluence_singleton_exists() -> None:
    from abt.retrievers import builtin_providers as bp

    assert bp.confluence_search_retriever is not None


def test_confluence_base_url_strips_trailing_wiki() -> None:
    assert confluence_base_url("https://org.atlassian.net/wiki") == "https://org.atlassian.net"
    assert confluence_base_url("https://org.atlassian.net/wiki/") == "https://org.atlassian.net"
    assert confluence_base_url("https://org.atlassian.net") == "https://org.atlassian.net"
    assert confluence_base_url("https://org.atlassian.net/") == "https://org.atlassian.net"


def test_confluence_page_url_no_double_wiki() -> None:
    """Base URL ending in /wiki must not produce /wiki/wiki/... page links."""
    fake_results = [
        {
            "content": {
                "id": "42",
                "title": "Deploy Guide",
                "space": {"key": "ENG"},
                "body": {"view": {"value": "content"}},
            }
        }
    ]
    with patch.dict(sys.modules, {"atlassian": _fake_atlassian_module(fake_results)}):
        out = ConfluenceSearchRetriever().retrieve(
            query="deploy",
            config={},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net/wiki", "username": "u", "api_token": "t"},
        )
    assert "/wiki/wiki/" not in out
    assert "/wiki/spaces/ENG/pages/42" in out


def test_confluence_cloud_false_passes_to_client() -> None:
    """Config key ``cloud: false`` must be forwarded to the Confluence client."""
    received: dict = {}

    class _CapturingConfluence:
        def __init__(self, **kw: object) -> None:
            received.update(kw)

        def cql(self, *_a: object, **_kw: object) -> dict:
            return {"results": []}

    fake_mod = types.ModuleType("atlassian")
    fake_mod.ConfluenceServer = _CapturingConfluence  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"atlassian": fake_mod}):
        ConfluenceSearchRetriever().retrieve(
            query="q",
            config={"cloud": "false"},
            project_root=Path("."),
            credentials={"url": "https://confluence.internal"},
        )
    assert received.get("cloud") is False


# ---------------------------------------------------------------------------
# JiraSearchRetriever
# ---------------------------------------------------------------------------


class _FakeJiraIssue:
    def __init__(self, key: str, summary: str, status: str = "Open") -> None:
        self.key = key
        self.fields = MagicMock()
        self.fields.summary = summary
        self.fields.status = MagicMock(name=status)
        self.fields.status.name = status
        self.fields.assignee = MagicMock()
        self.fields.assignee.displayName = "Jane Doe"
        self.fields.priority = MagicMock()
        self.fields.priority.name = "High"
        self.fields.description = "Some description"


def _fake_jira_module(issues: list) -> types.ModuleType:
    mod = types.ModuleType("jira")

    class _FakeJIRA:
        def __init__(self, **_kw: object) -> None:
            pass

        def search_issues(self, jql: str, **_kw: object) -> list:
            return issues

    mod.JIRA = _FakeJIRA
    return mod


def test_jira_import_error() -> None:
    real_import = __import__

    def _fake(name: str, *a: object, **kw: object) -> object:
        if name == "jira":
            raise ImportError("missing")
        return real_import(name, *a, **kw)

    with patch("builtins.__import__", side_effect=_fake):
        out = JiraSearchRetriever().retrieve(
            query="q", config={}, project_root=Path("."), credentials={"url": "https://x.atlassian.net"}
        )
    assert "[ERROR]" in out
    assert "jira" in out.lower()


def test_jira_missing_url() -> None:
    with patch.dict(sys.modules, {"jira": _fake_jira_module([])}):
        out = JiraSearchRetriever().retrieve(query="q", config={}, project_root=Path("."), credentials={})
    assert "[ERROR]" in out
    assert "url" in out.lower()


def test_jira_no_results() -> None:
    with patch.dict(sys.modules, {"jira": _fake_jira_module([])}):
        out = JiraSearchRetriever().retrieve(
            query="q",
            config={},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"},
        )
    assert "no Jira issues found" in out


def test_jira_formats_results() -> None:
    issues = [_FakeJiraIssue("ENG-42", "Pod restart loop in production")]
    with patch.dict(sys.modules, {"jira": _fake_jira_module(issues)}):
        out = JiraSearchRetriever().retrieve(
            query="pod crash",
            config={"max_results": 5},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"},
        )
    assert "ENG-42" in out
    assert "Pod restart loop" in out
    assert "Jane Doe" in out


def test_jira_projects_filter_in_jql() -> None:
    captured_jql: list[str] = []

    class _CapturingJIRA:
        def __init__(self, **_kw: object) -> None:
            pass

        def search_issues(self, jql: str, **_kw: object) -> list:
            captured_jql.append(jql)
            return []

    fake_mod = types.ModuleType("jira")
    fake_mod.JIRA = _CapturingJIRA  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"jira": fake_mod}):
        JiraSearchRetriever().retrieve(
            query="crash",
            config={"projects": "ENG,OPS"},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net"},
        )
    assert captured_jql and "ENG" in captured_jql[0] and "OPS" in captured_jql[0]


def test_jira_search_error_returns_message() -> None:
    class _ErrJIRA:
        def __init__(self, **_kw: object) -> None:
            pass

        def search_issues(self, *_a: object, **_kw: object) -> list:
            raise RuntimeError("auth failed")

    fake_mod = types.ModuleType("jira")
    fake_mod.JIRA = _ErrJIRA  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"jira": fake_mod}):
        out = JiraSearchRetriever().retrieve(
            query="q",
            config={},
            project_root=Path("."),
            credentials={"url": "https://x.atlassian.net"},
        )
    assert "[ERROR] jira_search failed" in out


def test_jira_singleton_exists() -> None:
    from abt.retrievers import builtin_providers as bp

    assert bp.jira_search_retriever is not None


def test_slack_search_retriever_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.retrievers.builtin_providers import SlackSearchRetriever

    called: dict[str, object] = {}

    def _fake(**kwargs: object) -> str:
        called.update(kwargs)
        return "## #eng\nchannel_id=C1"

    monkeypatch.setattr("abt.retrievers.builtin_providers.search_slack_messages", _fake)
    out = SlackSearchRetriever().retrieve(
        query="deploy",
        config={"max_results": 5, "channels": "C1", "match_mode": "token"},
        project_root=Path("."),
        credentials={"bot_token": "xoxb"},
    )
    assert "eng" in out
    assert called.get("channels") == "C1"
    assert called.get("limit") == 5
    assert called.get("match_mode") == "token"


def test_slack_search_singleton_exists() -> None:
    from abt.retrievers import builtin_providers as bp

    assert bp.slack_search_retriever is not None
