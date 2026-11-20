"""Wire-level tests for Jira writes — the real ``jira`` SDK against a local REST v2 mock.

``tests/unit/test_jira_write.py`` stubs the ``JIRA`` class outright, so it verifies our field
mapping but not what the SDK actually sends. These tests bind a localhost HTTP server and drive
the real SDK through it, which pins the things that break silently on an SDK upgrade:

* the endpoint and method (``POST /rest/api/2/issue``, ``PUT /rest/api/2/issue/{key}``)
* the exact JSON body, including that ``description`` is a **wiki-markup string** and not an
  ADF document — the SDK is v2-only, and a v3/ADF switch would surface here
* HTTP basic auth carrying the ``credentials.atlassian`` username and api_token

Hermetic (no outbound network, ephemeral localhost port) and fast, so these live in
``tests/unit/`` rather than ``tests/integration/`` — the latter is gated behind
``ABT_INTEGRATION_TESTS=1`` and would therefore skip in CI.
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from abt.integrations.atlassian.jira_write import add_jira_comment, create_jira_issue, edit_jira_issue

pytest.importorskip("jira", reason="requires abt-core[jira]")

_REQUESTS: list[dict[str, Any]] = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:  # keep pytest output clean
        pass

    def _record(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        _REQUESTS.append(
            {
                "method": method,
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "content_type": self.headers.get("Content-Type", ""),
                "body": json.loads(self.rfile.read(length)) if length else None,
            }
        )

    def _send(self, code: int, payload: object) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._record("GET")
        if "serverInfo" in self.path:
            return self._send(200, {"versionNumbers": [9, 0, 0], "deploymentType": "Cloud"})
        if "/field" in self.path:
            return self._send(200, [])
        if "/issue/" in self.path:
            key = self.path.split("/issue/")[1].split("?")[0]
            return self._send(200, {"id": "1", "key": key, "self": f"http://x/rest/api/2/issue/{key}", "fields": {}})
        return self._send(200, {})

    def do_POST(self) -> None:
        self._record("POST")
        if self.path.endswith("/issue"):
            return self._send(201, {"id": "10042", "key": "SANDBOX-42", "self": "http://x/rest/api/2/issue/10042"})
        return self._send(201, {"id": "9001"})

    def do_PUT(self) -> None:
        self._record("PUT")
        self._send(204, {})


@pytest.fixture
def jira_creds() -> Iterator[dict[str, str]]:
    _REQUESTS.clear()
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield {
            "url": f"http://127.0.0.1:{server.server_address[1]}",
            "username": "bot@example.com",
            "api_token": "s3cr3t",
        }
    finally:
        server.shutdown()
        server.server_close()


def _writes() -> list[dict[str, Any]]:
    return [r for r in _REQUESTS if r["method"] in {"POST", "PUT"}]


def test_create_issue_posts_v2_endpoint_with_expected_body(jira_creds: dict[str, str]) -> None:
    out = create_jira_issue(
        project="SANDBOX",
        summary="abt-core smoke",
        description="h3. Heading\n[~accountid:712020:abc] please review",
        issue_type="PII Data Access Request",
        labels=["TEAM-A", " access "],
        credentials=jira_creds,
    )
    assert out == f"Created SANDBOX-42: {jira_creds['url']}/browse/SANDBOX-42"

    post = next(r for r in _writes() if r["method"] == "POST")
    assert post["path"] == "/rest/api/2/issue"
    assert post["body"]["fields"] == {
        "project": {"key": "SANDBOX"},
        "summary": "abt-core smoke",
        "issuetype": {"name": "PII Data Access Request"},
        # A wiki-markup string, NOT an ADF {"type": "doc", ...} document.
        "description": "h3. Heading\n[~accountid:712020:abc] please review",
        "labels": ["TEAM-A", "access"],
    }


def test_edit_issue_puts_only_provided_fields(jira_creds: dict[str, str]) -> None:
    edit_jira_issue(
        issue_key="SANDBOX-42",
        description="updated body",
        labels=["TEAM-A", "recertify"],
        credentials=jira_creds,
    )
    put = next(r for r in _writes() if r["method"] == "PUT")
    assert put["path"] == "/rest/api/2/issue/SANDBOX-42"
    # The SDK always includes its own empty "update" alongside "fields"; assert on "fields".
    assert put["body"]["fields"] == {"description": "updated body", "labels": ["TEAM-A", "recertify"]}
    assert "summary" not in put["body"]["fields"]


def test_add_comment_posts_a_bare_string_body(jira_creds: dict[str, str]) -> None:
    add_jira_comment(
        issue_key="SANDBOX-42",
        body="[~accountid:712020:abc] ready for review",
        credentials=jira_creds,
    )
    post = next(r for r in _writes() if "/comment" in r["path"])
    assert post["path"] == "/rest/api/2/issue/SANDBOX-42/comment"
    # v2 takes {"body": "<str>"}; an ADF dict here would mean the SDK moved to v3.
    assert post["body"] == {"body": "[~accountid:712020:abc] ready for review"}


def test_writes_carry_basic_auth_from_credentials(jira_creds: dict[str, str]) -> None:
    create_jira_issue(project="SANDBOX", summary="auth check", credentials=jira_creds)
    post = next(r for r in _writes() if r["method"] == "POST")
    assert post["auth"].startswith("Basic ")
    assert base64.b64decode(post["auth"].split()[1]).decode() == "bot@example.com:s3cr3t"
    assert post["content_type"] == "application/json"
