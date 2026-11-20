"""Contract tests: abt's Confluence calls against the real ``atlassian-python-api`` classes.

Unit tests elsewhere fake the SDK, so they follow whatever abt calls and cannot notice when the SDK
changes (5.x moved ``Confluence(cloud=True)`` to the v2 API and renamed ``get_page_by_title(space=)``).
Here the SDK is real and only the HTTP layer is stubbed, so URLs and signatures are checked for real.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import create_autospec, patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests

pytest.importorskip("atlassian")

from atlassian import ConfluenceServer

from abt.adapters.confluence import (
    _find_page_by_title,
    _resolve_or_create_path,
    _update_page_direct,
    confluence_dispatcher,
)
from abt.core.orchestrator import RunResult
from abt.integrations.atlassian.client import confluence_client
from abt.integrations.atlassian.search import fetch_confluence_page, search_confluence_pages

_CREDS = {"url": "https://x.atlassian.net", "username": "u", "api_token": "t"}


class _Http:
    """Records requests made through ``requests.Session`` and answers with canned JSON."""

    def __init__(self, payload: dict[str, Any] | Callable[[str], dict[str, Any]]) -> None:
        self.payload = payload
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str) -> requests.Response:
        self.calls.append((method, url))
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp.headers["Content-Type"] = "application/json"
        payload = self.payload(url) if callable(self.payload) else self.payload
        resp._content = json.dumps(payload).encode()
        return resp

    @property
    def last(self) -> Any:
        return urlparse(self.calls[-1][1])


def _stub_http(payload: dict[str, Any] | Callable[[str], dict[str, Any]]) -> tuple[Any, _Http]:
    http = _Http(payload)

    def request(_session: requests.Session, method: str, url: str, **_kw: Any) -> requests.Response:
        return http.request(method, url)

    return patch.object(requests.Session, "request", request), http


def test_cloud_client_targets_the_wiki_rest_v1_api() -> None:
    client, base_url = confluence_client(_CREDS, context="test", cloud=True)
    assert isinstance(client, ConfluenceServer)
    # 5.0.0-5.0.2 appended ``/rest/api/1.0`` here and broke every request; the extra's floor excludes them.
    assert client.url == "https://x.atlassian.net/wiki"
    assert base_url == "https://x.atlassian.net"


def test_server_client_keeps_the_configured_url() -> None:
    client, _ = confluence_client({**_CREDS, "url": "https://confluence.internal"}, context="test", cloud=False)
    assert client.url == "https://confluence.internal"


def test_search_sends_cql_to_wiki_rest_api_search() -> None:
    results = {"results": [{"content": {"id": "7", "title": "Codeartifact", "space": {"key": "Engineering"}}}]}
    patcher, http = _stub_http(results)
    with patcher:
        out = search_confluence_pages(
            query="codeartifact", spaces="Engineering", include_body=False, credentials=_CREDS
        )
    assert http.last.path == "/wiki/rest/api/search"
    assert 'space IN ("Engineering")' in parse_qs(http.last.query)["cql"][0]
    assert "Codeartifact" in out and "/wiki/spaces/Engineering/pages/7" in out


def _search_like_confluence(url: str) -> dict[str, Any]:
    """Answer like ``/rest/api/search``: only the ``content.``-prefixed expands reach the nested page."""
    expand = parse_qs(urlparse(url).query).get("expand", [""])[0].split(",")
    content: dict[str, Any] = {"id": "7", "title": "Codeartifact"}
    if "content.space" in expand:
        content["space"] = {"key": "Engineering"}
    if "content.body.view" in expand:
        content["body"] = {"view": {"value": "<p>page body</p>"}}
    return {"results": [{"content": content, "excerpt": "", "url": "/spaces/Engineering/pages/7/Codeartifact"}]}


def test_search_expands_the_nested_content_object() -> None:
    """``expand`` applies to ``content``; unprefixed values are ignored and drop the space key and body."""
    patcher, http = _stub_http(_search_like_confluence)
    with patcher:
        out = search_confluence_pages(query="codeartifact", credentials=_CREDS)
    assert parse_qs(http.last.query)["expand"] == ["content.space,content.title,content.body.view"]
    assert "/wiki/spaces/Engineering/pages/7" in out
    assert "Space: Engineering" in out and "page body" in out


def test_search_without_body_still_expands_space() -> None:
    patcher, http = _stub_http(_search_like_confluence)
    with patcher:
        out = search_confluence_pages(query="codeartifact", include_body=False, credentials=_CREDS)
    assert parse_qs(http.last.query)["expand"] == ["content.space,content.title"]
    assert "Space: Engineering" in out and "page body" not in out


def test_fetch_page_reads_wiki_rest_api_content() -> None:
    page = {"id": "123", "title": "T", "body": {"view": {"value": "<p>hello</p>"}}}
    patcher, http = _stub_http(page)
    with patcher:
        out = fetch_confluence_page(page_id="123", credentials=_CREDS)
    assert http.last.path == "/wiki/rest/api/content/123"
    assert parse_qs(http.last.query)["expand"] == ["body.view,version,space,title"]
    assert "hello" in out


def test_dispatcher_calls_match_the_sdk_signatures() -> None:
    """``create_autospec`` rejects any call whose arguments the real SDK method would not accept."""
    client = create_autospec(ConfluenceServer, instance=True)
    client.get_page_by_title.return_value = None
    client.create_page.side_effect = [{"id": "PARENT"}, {"id": "NEW"}]
    with patch("abt.adapters.confluence.confluence_client", return_value=(client, "")):
        confluence_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"space_key": "MOCK", "title": "t", "parent_path": "A", "create_parents": True},
            credentials=_CREDS,
        )
    assert client.create_page.call_count == 2


def test_update_page_puts_to_wiki_rest_api_content() -> None:
    patcher, http = _stub_http({"id": "123"})
    client, _ = confluence_client(_CREDS, context="test")
    with patcher:
        _update_page_direct(
            client, page_id="123", title="t", body="b", current_version=4, representation="storage", minor_edit=True
        )
    assert http.calls[-1][0] == "PUT"
    assert http.last.path == "/wiki/rest/api/content/123"
    assert parse_qs(http.last.query)["status"] == ["current"]


def test_parent_lookup_queries_wiki_rest_api_content_by_space_and_title() -> None:
    patcher, http = _stub_http({"results": [{"id": "9", "title": "Parent"}]})
    client, _ = confluence_client(_CREDS, context="test")
    with patcher:
        parent_id = _resolve_or_create_path(client, "MOCK", ["Parent"], create_parents=False, representation="storage")
    assert parent_id == "9"
    assert http.last.path == "/wiki/rest/api/content"
    query = parse_qs(http.last.query)
    assert query["spaceKey"] == ["MOCK"] and query["title"] == ["Parent"]


def test_missing_page_is_none_not_an_empty_results_envelope() -> None:
    """SDK 5 returns ``{"results": []}`` for a missing page; that must not read as "page exists"."""
    patcher, _ = _stub_http({"results": []})
    client, _ = confluence_client(_CREDS, context="test")
    with patcher:
        assert _find_page_by_title(client, "MOCK", "Missing", expand="version,title") is None
        with pytest.raises(ValueError, match="not found"):
            _resolve_or_create_path(client, "MOCK", ["Missing"], create_parents=False, representation="storage")
