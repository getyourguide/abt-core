"""Tests for ``abt.integrations.atlassian.search``."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from abt.integrations._resilience import IntegrationError
from abt.integrations.atlassian.search import (
    build_confluence_cql,
    build_jira_jql,
    confluence_base_url,
    fetch_confluence_page,
    fetch_jira_issue,
    format_confluence_results,
    format_jira_issues,
    jira_client,
    parse_confluence_page_ref,
    search_confluence_pages,
    search_jira_issues,
    strip_html,
)


def test_strip_html_removes_tags() -> None:
    assert strip_html("<b>hello</b> <i>world</i>") == "hello world"


def test_confluence_base_url_strips_trailing_wiki() -> None:
    assert confluence_base_url("https://org.atlassian.net/wiki") == "https://org.atlassian.net"


def test_build_confluence_cql_spaces() -> None:
    cql = build_confluence_cql("pods", spaces="ENG,OPS")
    assert "ENG" in cql and "OPS" in cql and 'text ~ "pods"' in cql


def test_build_jira_jql_projects() -> None:
    jql = build_jira_jql("crash", projects="ENG,OPS")
    assert "ENG" in jql and "OPS" in jql


def test_build_jira_jql_rejects_invalid_project_key() -> None:
    with pytest.raises(ValueError, match="Invalid Jira project"):
        build_jira_jql("crash", projects="ENG) OR project = X")


@pytest.mark.parametrize("key", ["Engineering", "ENG", "DA_2", "my-space", "~712020:abc-123", "~jdoe"])
def test_build_confluence_cql_accepts_real_space_keys(key: str) -> None:
    assert f'space IN ("{key}")' in build_confluence_cql("pods", spaces=key)


def test_build_confluence_cql_accepts_mixed_case_and_multiple_keys() -> None:
    cql = build_confluence_cql("pods", spaces=" Engineering , MOCK ")
    assert 'space IN ("Engineering", "MOCK")' in cql


@pytest.mark.parametrize(
    "key",
    ['DA", type = page AND text ~ "x', 'Eng") OR space = ("X', "a b", "ENG\\", "-lead", "Eng\u00e7", "E;G"],
)
def test_build_confluence_cql_rejects_keys_that_could_escape_the_literal(key: str) -> None:
    with pytest.raises(ValueError, match="Invalid Confluence space"):
        build_confluence_cql("pods", spaces=key)


def test_invalid_confluence_space_error_points_to_the_url_key() -> None:
    with pytest.raises(ValueError, match=r"/wiki/spaces/<KEY>/"):
        build_confluence_cql("pods", spaces="not a key")


def test_blank_confluence_spaces_adds_no_filter() -> None:
    assert "space IN" not in build_confluence_cql("pods", spaces=" , ")


@pytest.mark.parametrize("key", ["Engineering", "eng", "~jdoe"])
def test_build_jira_jql_still_requires_uppercase_project_keys(key: str) -> None:
    """Jira project keys are interpolated unquoted into JQL, so they stay strictly validated."""
    with pytest.raises(ValueError, match="Invalid Jira project"):
        build_jira_jql("crash", projects=key)


def _fake_atlassian_module(cql_results: list[dict]) -> types.ModuleType:
    mod = types.ModuleType("atlassian")

    class _FakeConfluence:
        def __init__(self, **_kw: object) -> None:
            pass

        def cql(self, cql: str, limit: int = 25, expand: str = "") -> dict:
            return {"results": cql_results}

    mod.ConfluenceServer = _FakeConfluence
    return mod


def test_search_confluence_pages_no_results() -> None:
    with patch.dict(sys.modules, {"atlassian": _fake_atlassian_module([])}):
        out = search_confluence_pages(
            query="q",
            credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"},
        )
    assert "no Confluence results found" in out


def test_search_confluence_pages_formats() -> None:
    fake_results = [
        {
            "content": {
                "id": "123",
                "title": "My Page",
                "space": {"key": "ENG"},
                "body": {"view": {"value": "<p>content</p>"}},
            }
        }
    ]
    with patch.dict(sys.modules, {"atlassian": _fake_atlassian_module(fake_results)}):
        out = search_confluence_pages(
            query="x",
            credentials={"url": "https://x.atlassian.net/wiki", "username": "u", "api_token": "t"},
        )
    assert "My Page" in out and "/wiki/spaces/ENG/pages/123" in out
    assert "/wiki/wiki/" not in out


class _FakeJiraIssue:
    def __init__(self, key: str, summary: str) -> None:
        self.key = key
        self.fields = MagicMock()
        self.fields.summary = summary
        self.fields.status = MagicMock(name="Open")
        self.fields.status.name = "Open"
        self.fields.assignee = MagicMock()
        self.fields.assignee.displayName = "Jane"
        self.fields.priority = MagicMock()
        self.fields.priority.name = "High"
        self.fields.description = "desc"


def _fake_jira_module(issues: list) -> types.ModuleType:
    mod = types.ModuleType("jira")

    class _FakeJIRA:
        def __init__(self, **_kw: object) -> None:
            pass

        def search_issues(self, jql: str, **_kw: object) -> list:
            return issues

    mod.JIRA = _FakeJIRA
    return mod


def test_jira_client_strips_wiki_suffix() -> None:
    """credentials.atlassian.url is shared with Confluence; Jira's client 404s if given the /wiki base."""
    captured: dict[str, object] = {}

    class _FakeJIRA:
        def __init__(self, **kw: object) -> None:
            captured.update(kw)

    mod = types.ModuleType("jira")
    mod.JIRA = _FakeJIRA
    with patch.dict(sys.modules, {"jira": mod}):
        _client, url = jira_client(
            {"url": "https://x.atlassian.net/wiki", "username": "u", "api_token": "t"},
            context="test",
        )
    assert url == "https://x.atlassian.net"
    assert captured["server"] == "https://x.atlassian.net"


def test_jira_and_confluence_clients_set_a_request_timeout() -> None:
    from abt.integrations.atlassian.client import ATLASSIAN_TIMEOUT_SECONDS, confluence_client

    captured: dict[str, dict[str, object]] = {}

    def _fake(name: str) -> type:
        class _Client:
            def __init__(self, **kw: object) -> None:
                captured[name] = kw

        return _Client

    jira_mod = types.ModuleType("jira")
    jira_mod.JIRA = _fake("jira")
    atl_mod = types.ModuleType("atlassian")
    atl_mod.ConfluenceServer = _fake("confluence")
    creds = {"server": "https://x.atlassian.net", "email": "u", "api_token": "t"}
    with patch.dict(sys.modules, {"jira": jira_mod, "atlassian": atl_mod}):
        jira_client(creds, context="test")
        confluence_client(creds, context="test")
    assert captured["jira"]["timeout"] == ATLASSIAN_TIMEOUT_SECONDS
    assert captured["confluence"]["timeout"] == ATLASSIAN_TIMEOUT_SECONDS
    assert captured["jira"]["basic_auth"] == ("u", "t")


def test_jira_client_missing_package_names_the_extra() -> None:
    with patch.dict(sys.modules, {"jira": None}), pytest.raises(ImportError, match=r"abt-core\[jira\]"):
        jira_client({"url": "https://x"}, context="test")


def test_search_jira_issues_formats() -> None:
    issues = [_FakeJiraIssue("ENG-1", "Summary")]
    with patch.dict(sys.modules, {"jira": _fake_jira_module(issues)}):
        out = search_jira_issues(
            query="q",
            credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"},
        )
    assert "ENG-1" in out and "Summary" in out


def test_format_jira_issues_empty() -> None:
    assert "no Jira issues found" in format_jira_issues([], base_url="https://x.atlassian.net")


def test_format_confluence_results_empty() -> None:
    assert "no Confluence results found" in format_confluence_results([], base_url="https://x.atlassian.net")


def test_format_confluence_results_missing_space_key() -> None:
    results = [{"content": {"id": "999", "title": "Orphan", "body": {"view": {"value": ""}}}}]
    out = format_confluence_results(results, base_url="https://x.atlassian.net")
    assert "/spaces//pages/" not in out
    assert "/wiki/pages/999" in out


# --- query building -------------------------------------------------------------------------------


def test_a_trailing_backslash_cannot_swallow_the_closing_quote_of_a_jql_literal() -> None:
    """``foo\\`` used to end the literal with an escaped quote, so Jira answered 400 'quoted string not completed'."""
    assert build_jira_jql("foo\\") == 'text ~ "foo\\\\" ORDER BY updated DESC'


def test_a_trailing_backslash_is_dropped_from_cql_text_because_lucene_rejects_it() -> None:
    """Confluence answered 'The query cannot be parsed' for ``text ~ "foo\\\\"``; a backslash elsewhere is fine."""
    assert build_confluence_cql("foo \\") == 'text ~ "foo" AND type = page ORDER BY lastmodified DESC'
    assert build_confluence_cql("a \\ b") == 'text ~ "a \\\\ b" AND type = page ORDER BY lastmodified DESC'


def test_a_cql_query_of_only_backslashes_asks_for_keywords() -> None:
    with pytest.raises(ValueError, match="no searchable text"):
        build_confluence_cql("\\\\")


# --- references -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "key"),
    [
        ("ENG-123", "ENG-123"),
        (" eng-123 ", "ENG-123"),
        ("https://x.atlassian.net/browse/ENG-123", "ENG-123"),
        ("https://x.atlassian.net/browse/ENG-123?focusedCommentId=9", "ENG-123"),
        ("https://x.atlassian.net/jira/software/projects/ENG/boards/4?selectedIssue=ENG-7", "ENG-7"),
        ("DA_2-45", "DA_2-45"),
    ],
)
def test_extract_jira_issue_key(ref: str, key: str) -> None:
    from abt.integrations.atlassian.search import extract_jira_issue_key

    assert extract_jira_issue_key(ref) == key


@pytest.mark.parametrize("ref", ["", "  ", "ENG", "123", "https://x.atlassian.net/jira/dashboards", "two words-1"])
def test_extract_jira_issue_key_rejects_what_is_not_an_issue(ref: str) -> None:
    from abt.integrations.atlassian.search import extract_jira_issue_key

    with pytest.raises(ValueError, match=r"issue_key must not be empty|Could not find a Jira issue key"):
        extract_jira_issue_key(ref)


def _tiny(page_id: int) -> str:
    """The ``/wiki/x/<code>`` short code Confluence derives from a page id (little-endian bytes, trailing A dropped)."""
    import base64

    raw = page_id.to_bytes((page_id.bit_length() + 7) // 8, "little")
    return base64.urlsafe_b64encode(raw).decode().rstrip("=").rstrip("A")


@pytest.mark.parametrize(
    ("ref", "page_id"),
    [
        ("https://x.atlassian.net/wiki/pages/viewpage.action?pageId=4242424242", "4242424242"),
        ("https://x.atlassian.net/wiki/spaces/ENG/pages/edit-v2/4242424242", "4242424242"),
        ("https://x.atlassian.net/wiki/spaces/ENG/pages/4242424242", "4242424242"),
        (f"https://x.atlassian.net/wiki/x/{_tiny(4242424242)}", "4242424242"),
        # a zero last sextet is left off by Confluence, so this code has 5 characters, not 6
        (f"https://x.atlassian.net/wiki/x/{_tiny(68301910)}", "68301910"),
    ],
)
def test_parse_confluence_page_ref_reads_every_url_form_confluence_hands_out(ref: str, page_id: str) -> None:
    assert parse_confluence_page_ref(ref) == page_id


def test_the_short_link_fixture_covers_the_dropped_sextet_case() -> None:
    assert len(_tiny(68301910)) == 5


# --- errors ---------------------------------------------------------------------------------------


def test_a_jira_failure_reaches_the_model_as_the_services_message_only() -> None:
    """The SDK's own text carries the request URL and a response-header dump (account id, cookies)."""
    pytest.importorskip("jira")
    import json

    import requests
    from jira.exceptions import JIRAError

    from abt.integrations._resilience import IntegrationError, format_integration_error
    from abt.integrations.atlassian.search import _raise_atlassian_error

    response = requests.Response()
    response.status_code = 404
    response.headers["X-Aaccountid"] = "account-secret"
    body = json.dumps({"errorMessages": ["Issue does not exist or you do not have permission to see it."]})
    exc = JIRAError(status_code=404, text=body, url="https://x.atlassian.net/rest/api/2/issue/ENG-1", response=response)
    assert "account-secret" in str(exc)

    with pytest.raises(IntegrationError) as caught:
        _raise_atlassian_error("jira_view", exc)
    text = format_integration_error(caught.value)
    assert "account-secret" not in text and "response headers" not in text and "rest/api" not in text
    assert text.startswith("[ERROR] jira_view failed: Issue does not exist or you do not have permission")
    assert "cannot see it" in text and "(HTTP 404)" in text


def test_a_field_level_jira_error_names_the_field() -> None:
    pytest.importorskip("jira")
    import json

    from jira.exceptions import JIRAError

    from abt.integrations._resilience import IntegrationError
    from abt.integrations.atlassian.search import _raise_atlassian_error

    body = json.dumps({"errorMessages": [], "errors": {"issuetype": "The issue type selected is invalid."}})
    with pytest.raises(IntegrationError, match=r"issuetype: The issue type selected is invalid\."):
        _raise_atlassian_error("jira_create_issue", JIRAError(status_code=400, text=body))


def test_a_confluence_failure_uses_the_message_field_and_401_says_to_check_the_token() -> None:
    import json

    import requests

    from abt.integrations._resilience import IntegrationError
    from abt.integrations.atlassian.search import _raise_atlassian_error

    response = requests.Response()
    response.status_code = 401
    response._content = json.dumps({"statusCode": 401, "message": "Unauthorized"}).encode()
    with pytest.raises(IntegrationError, match="Unauthorized") as caught:
        _raise_atlassian_error("confluence_search", requests.HTTPError("401 Client Error: url", response=response))
    assert caught.value.hint is not None and "api_token" in caught.value.hint


def test_a_failure_without_an_http_response_keeps_its_own_text() -> None:
    from abt.integrations._resilience import IntegrationError
    from abt.integrations.atlassian.search import _raise_atlassian_error

    with pytest.raises(IntegrationError, match="connection refused"):
        _raise_atlassian_error("jira_search", ConnectionError("connection refused"))


# --- search ---------------------------------------------------------------------------------------

_CREDS = {"url": "https://x.atlassian.net", "username": "u", "api_token": "t"}


class _Page(list):
    """What Jira Cloud's enhanced search returns: the issues plus a next-page token when more matched."""

    def __init__(self, items: list, next_page_token: str | None = None) -> None:
        super().__init__(items)
        self.nextPageToken = next_page_token


def _jira_search_client(issues: _Page) -> tuple[MagicMock, Any]:
    client = MagicMock()
    client.search_issues.return_value = issues
    return client, patch(
        "abt.integrations.atlassian.search.jira_client", return_value=(client, "https://x.atlassian.net")
    )


def test_jira_search_says_when_more_issues_matched() -> None:
    _client, patcher = _jira_search_client(_Page([_FakeJiraIssue("ENG-1", "One")], next_page_token="abc"))
    with patcher:
        out = search_jira_issues(query="q", limit=1, credentials=_CREDS)
    assert "[NOTE] More results exist beyond these 1" in out


def test_jira_search_is_silent_when_the_page_is_the_last() -> None:
    _client, patcher = _jira_search_client(_Page([_FakeJiraIssue("ENG-1", "One")]))
    with patcher:
        assert "[NOTE]" not in search_jira_issues(query="q", credentials=_CREDS)


def test_jira_search_runs_a_raw_jql_as_given_and_echoes_it_when_nothing_matches() -> None:
    client, patcher = _jira_search_client(_Page([]))
    jql = 'assignee = currentUser() AND status = "In Progress"'
    with patcher:
        out = search_jira_issues(jql=jql, credentials=_CREDS)
    assert client.search_issues.call_args.args[0] == jql
    assert out == f"(no Jira issues found for JQL: {jql})"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "Pass query"),
        ({"query": "a", "jql": "project = X"}, "not both"),
        ({"projects": "ENG", "jql": "project = X"}, "not both"),
    ],
)
def test_jira_search_refuses_an_ambiguous_or_empty_request(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        search_jira_issues(credentials=_CREDS, **kwargs)


def _confluence_client(response: dict) -> tuple[MagicMock, Any]:
    client = MagicMock()
    client.cql.return_value = response
    return client, patch(
        "abt.integrations.atlassian.search.confluence_client", return_value=(client, "https://x.atlassian.net")
    )


def _hit(page_id: str, title: str, **extra: Any) -> dict:
    return {"content": {"id": page_id, "title": title, "space": {"key": "ENG"}}, **extra}


def test_confluence_search_says_when_more_pages_matched_and_shows_when_each_changed() -> None:
    _client, patcher = _confluence_client(
        {"results": [_hit("1", "Runbook", lastModified="2026-11-08T13:03:00.000Z")], "totalSize": 40}
    )
    with patcher:
        out = search_confluence_pages(query="runbook", include_body=False, credentials=_CREDS)
    assert "Updated: 2026-11-08" in out
    assert "[NOTE] More results exist beyond these 1" in out


def test_confluence_search_is_silent_when_every_match_is_shown() -> None:
    _client, patcher = _confluence_client({"results": [_hit("1", "Runbook")], "totalSize": 1})
    with patcher:
        assert "[NOTE]" not in search_confluence_pages(query="runbook", credentials=_CREDS)


def test_confluence_search_runs_a_raw_cql_as_given_and_echoes_it_when_nothing_matches() -> None:
    client, patcher = _confluence_client({"results": [], "totalSize": 0})
    cql = 'label = "runbook" AND type = page'
    with patcher:
        out = search_confluence_pages(cql=cql, credentials=_CREDS)
    assert client.cql.call_args.args[0] == cql
    assert out == f"(no Confluence results found for CQL: {cql})"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "Pass query"),
        ({"query": "a", "cql": "type = page"}, "not both"),
        ({"spaces": "ENG", "cql": "x"}, "not both"),
    ],
)
def test_confluence_search_refuses_an_ambiguous_or_empty_request(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        search_confluence_pages(credentials=_CREDS, **kwargs)


# --- reading one issue ----------------------------------------------------------------------------


def _person(name: str, account_id: str) -> SimpleNamespace:
    return SimpleNamespace(displayName=name, accountId=account_id)


def _full_issue(*, description: str) -> SimpleNamespace:
    named = lambda n: SimpleNamespace(name=n)  # noqa: E731 - tiny local factory
    other = SimpleNamespace(key="ENG-2", fields=SimpleNamespace(summary="Blocked work", status=named("To Do")))
    fields = SimpleNamespace(
        summary="Checkout times out",
        status=named("In Progress"),
        issuetype=named("Bug"),
        priority=named("High"),
        resolution=None,
        assignee=_person("Ada Lovelace", "acc-ada"),
        reporter=_person("Grace Hopper", "acc-grace"),
        labels=["payments", "q4"],
        components=[named("Checkout")],
        fixVersions=[],
        created="2026-11-01T09:30:00.000+0100",
        updated="2026-11-08T13:03:00.000+0100",
        parent=None,
        issuelinks=[
            SimpleNamespace(type=SimpleNamespace(outward="blocks", inward="is blocked by"), outwardIssue=other)
        ],
        description=description,
    )
    return SimpleNamespace(key="ENG-1", fields=fields)


def _comment(author: str, body: str, day: int) -> SimpleNamespace:
    return SimpleNamespace(
        author=_person(author, f"acc-{author}"), body=body, created=f"2026-11-0{day}T10:00:00.000+0100"
    )


def _fetch(
    issue: SimpleNamespace, *, newest: list[SimpleNamespace] | None = None, ref: str = "ENG-1", **kwargs: Any
) -> tuple[str, MagicMock]:
    client = MagicMock()
    client.issue.return_value = issue
    client.comments.return_value = newest or []
    with patch("abt.integrations.atlassian.search.jira_client", return_value=(client, "https://x.atlassian.net")):
        return fetch_jira_issue(ref, credentials=_CREDS, **kwargs), client


def test_jira_view_returns_the_whole_description_not_its_first_600_characters() -> None:
    """A view that stops at 600 characters left no way to read the rest of a 3,000 character description."""
    description = "Steps: " + "reproduce the failure. " * 130 + "FINAL-LINE"
    assert len(description) > 2500
    out, _client = _fetch(_full_issue(description=description))
    assert "FINAL-LINE" in out
    assert "## Description" in out


def test_jira_view_shows_the_facts_people_links_and_newest_comments_first() -> None:
    # the endpoint is asked for one row more than shown; that row only proves older comments exist
    fetched = [_comment("new", "third", 4), _comment("mid", "second", 3), _comment("old", "first", 2)]
    out, client = _fetch(_full_issue(description="d"), newest=fetched, comments=2)
    assert "- **Type**: Bug" in out and "- **Labels**: payments, q4" in out and "- **Components**: Checkout" in out
    assert "- **Assignee**: Ada Lovelace (acc-ada)" in out and "- **Reporter**: Grace Hopper (acc-grace)" in out
    assert "- **Created**: 2026-11-01T09:30:00+0100" in out
    assert "- blocks ENG-2: Blocked work [To Do]" in out
    assert "Comments (newest first, 2 shown)" in out
    assert out.index("third") < out.index("second")
    assert "\nfirst\n" not in out
    assert "[NOTE] Older comments exist; raise comments to read them." in out
    client.comments.assert_called_once_with("ENG-1", order_by="-created", max_results=3)


def test_jira_view_does_not_download_the_issues_capped_comment_field_as_well() -> None:
    """The embedded ``comment`` field holds only 20 of 22 comments and its bodies duplicated the endpoint's."""
    _out, client = _fetch(_full_issue(description="d"), newest=[_comment("a", "x", 2)])
    assert "comment" not in client.issue.call_args.kwargs["fields"]


def test_jira_view_is_silent_when_every_comment_fits() -> None:
    out, _client = _fetch(_full_issue(description="d"), newest=[_comment("a", "only", 2)], comments=5)
    assert "Comments (newest first, 1 shown)" in out and "[NOTE]" not in out


def test_jira_view_at_the_ceiling_says_older_comments_cannot_be_shown() -> None:
    fetched = [_comment("a", f"c{n}", 2) for n in range(51)]
    out, _client = _fetch(_full_issue(description="d"), newest=fetched, comments=50)
    assert "Comments (newest first, 50 shown)" in out
    assert "[NOTE] Older comments exist beyond the 50 newest, which is the most this tool shows." in out


def test_jira_view_does_not_credit_a_comment_without_an_author_to_nobody_in_particular() -> None:
    orphan = SimpleNamespace(author=None, body="from a deleted account", created="2026-11-02T10:00:00.000+0100")
    out, _client = _fetch(_full_issue(description="d"), newest=[orphan])
    assert "### unknown author · 2026-11-02T10:00:00+0100" in out and "unassigned ·" not in out


def test_jira_view_can_skip_comments() -> None:
    out, client = _fetch(_full_issue(description="d"), newest=[_comment("a", "hello", 2)], comments=0)
    assert "Comments" not in out and "hello" not in out
    client.comments.assert_not_called()


@pytest.mark.parametrize("ref", ["https://x.atlassian.net/browse/ENG-1", "eng-1"])
def test_jira_view_accepts_a_browse_url_and_a_lowercase_key(ref: str) -> None:
    _out, client = _fetch(_full_issue(description="d"), ref=ref)
    assert client.issue.call_args.args[0] == "ENG-1"


# --- reading one page -----------------------------------------------------------------------------


def _page_client(html: str, **page: Any) -> Any:
    client = MagicMock()
    client.get_page_by_id.return_value = {
        "id": "42",
        "title": "Runbook",
        "space": {"key": "ENG"},
        "version": {"when": "2026-11-08T10:00:00.000Z"},
        "body": {"view": {"value": html}},
        **page,
    }
    return client, patch(
        "abt.integrations.atlassian.search.confluence_client", return_value=(client, "https://x.atlassian.net")
    )


def test_confluence_view_keeps_structure_and_link_targets() -> None:
    html = '<h2>Steps</h2><p>See <a href="/wiki/spaces/ENG/pages/9/Other">the other page</a>.</p><ul><li>one</li></ul>'
    client, patcher = _page_client(html)
    with patcher:
        out = fetch_confluence_page(page_id="42", credentials=_CREDS)
    assert out.startswith("# Runbook\nSpace: ENG · Updated: 2026-11-08\n\n## Steps")
    assert "[the other page](https://x.atlassian.net/wiki/spaces/ENG/pages/9/Other)" in out
    assert "- one" in out
    assert client.get_page_by_id.call_args.kwargs["expand"] == "body.view,version,space,title"


def test_confluence_view_pages_a_long_page_so_the_whole_text_is_reachable() -> None:
    """A page past the output cap used to be cut with no way to read the rest."""
    html = "".join(f"<p>paragraph {i:05d} " + "x" * 90 + "</p>" for i in range(1500))
    _client, patcher = _page_client(html)
    seen: list[str] = []
    offset = 0
    with patcher:
        while True:
            out = fetch_confluence_page(page_id="42", offset=offset, credentials=_CREDS)
            seen.append(out)
            marker = "Call again with offset="
            if marker not in out:
                break
            offset = int(out.split(marker)[1].split(" ")[0])
    assert len(seen) == 3
    joined = "\n".join(seen)
    assert "paragraph 00000" in joined and "paragraph 01499" in joined
    assert all(len(part) < 61_000 for part in seen)
    assert seen[0].rstrip().endswith("to read on.") and "[NOTE]" not in seen[-1]


def test_confluence_view_rejects_an_offset_past_the_end() -> None:
    _client, patcher = _page_client("<p>short</p>")
    with patcher, pytest.raises(ValueError, match="past the end"):
        fetch_confluence_page(page_id="42", offset=5000, credentials=_CREDS)


def test_confluence_view_of_an_empty_page_steers_to_search() -> None:
    _client, patcher = _page_client("<div></div>")
    with patcher, pytest.raises(IntegrationError, match="no extractable text") as caught:
        fetch_confluence_page(page_id="42", credentials=_CREDS)
    assert "confluence_search" in (caught.value.hint or "")


@pytest.mark.parametrize("exc", [TimeoutError(), Exception("")])
def test_an_exception_with_no_message_text_still_becomes_a_steering_error(exc: Exception) -> None:
    """``str(exc).splitlines()[0]`` raised IndexError here and hid the real failure."""
    from abt.integrations._resilience import IntegrationError
    from abt.integrations.atlassian.search import _raise_atlassian_error

    with pytest.raises(IntegrationError, match=f"jira_search failed: {type(exc).__name__}"):
        _raise_atlassian_error("jira_search", exc)


def test_a_confluence_v2_style_errors_list_is_read_not_crashed_on() -> None:
    """``errors`` is a list of objects in newer Atlassian bodies; ``.items()`` on it raised AttributeError."""
    import json

    import requests

    from abt.integrations._resilience import IntegrationError
    from abt.integrations.atlassian.search import _raise_atlassian_error

    response = requests.Response()
    response.status_code = 400
    response._content = json.dumps(
        {"errors": [{"status": 400, "title": "Bad request", "detail": "Invalid space"}]}
    ).encode()
    with pytest.raises(IntegrationError, match="Bad request: Invalid space") as caught:
        _raise_atlassian_error("confluence_search", requests.HTTPError("400", response=response))
    assert caught.value.status_code == 400


@pytest.mark.parametrize(
    "body",
    [{"errorMessages": "one string"}, {"errors": ["plain", 7]}, {"errors": [{}]}, {"errors": None, "message": "m"}],
)
def test_unusual_error_body_shapes_never_break_the_error_path(body: dict) -> None:
    import json

    import requests

    from abt.integrations._resilience import IntegrationError
    from abt.integrations.atlassian.search import _raise_atlassian_error

    response = requests.Response()
    response.status_code = 400
    response._content = json.dumps(body).encode()
    with pytest.raises(IntegrationError):
        _raise_atlassian_error("jira_search", requests.HTTPError("400", response=response))


def test_strip_html_decodes_entities_and_drops_style_and_script_text() -> None:
    """29 of 156 live search excerpts showed ``&amp;`` and friends as literal text."""
    html = "<style>p { color: red }</style><p>Tom &amp; Jerry&nbsp;&lt;3</p><script>alert(1)</script>"
    assert strip_html(html) == "Tom & Jerry <3"


@pytest.mark.parametrize("url", ["http://x.atlassian.net", "HTTP://jira.example.com/wiki"])
def test_atlassian_site_refuses_plain_http(url: str) -> None:
    from abt.integrations.atlassian.client import atlassian_site

    with pytest.raises(ValueError, match="must use https"):
        atlassian_site({"url": url, "username": "u", "api_token": "t"}, context="test")


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080", "http://localhost:9000", "https://x.atlassian.net"])
def test_atlassian_site_accepts_https_and_loopback_http(url: str) -> None:
    from abt.integrations.atlassian.client import atlassian_site

    assert atlassian_site({"url": url, "username": "u", "api_token": "t"}, context="test")[0] == url
