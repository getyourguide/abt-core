"""Unit tests for GitHub context provider and adapter."""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

from abt.adapters.github import client as github_client
from abt.adapters.github.client import (
    fetch_github_directory,
    fetch_github_file,
    get_github_token,
    github_credentials_configured,
)
from abt.adapters.github.context_fetch import fetch_file
from abt.profiles.models import ProfileTarget


def _mock_urlopen_response(payload: dict) -> MagicMock:
    body = json.dumps(payload).encode("utf-8")
    cm = MagicMock()
    cm.read.return_value = body
    cm.__enter__.return_value = cm
    cm.__exit__.return_value = None
    return cm


def test_get_github_token_override_wins_profile_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "from_env")
    prof = ProfileTarget(
        type="bedrock",
        model_id="m",
        credentials={"github": {"token": "from_profile"}},
    )
    assert get_github_token(token_override="inline", profile=prof) == "inline"
    assert get_github_token(token_override=None, profile=prof) == "from_profile"
    assert get_github_token(token_override="", profile=prof) == "from_profile"
    assert get_github_token(token_override="  ", profile=prof) == "from_profile"


def test_get_github_token_env_when_no_profile_cred(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "envtok")
    prof = ProfileTarget(type="bedrock", model_id="m", credentials={})
    assert get_github_token(profile=prof) == "envtok"


def test_github_credentials_configured_false_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    prof = ProfileTarget(type="bedrock", model_id="m", credentials={})
    assert not github_credentials_configured(profile=prof)


def test_fetch_github_file_success() -> None:
    raw_md = "# Title\n\nbody"
    b64 = base64.b64encode(raw_md.encode("utf-8")).decode("ascii")
    payload = {"type": "file", "encoding": "base64", "content": b64 + "\n"}
    cm = _mock_urlopen_response(payload)
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=cm) as mock_open:
        out = fetch_github_file(
            repo="o/r",
            path="README.md",
            ref="main",
            token_override="tok",
        )
    assert out == raw_md
    mock_open.assert_called_once()
    req = mock_open.call_args[0][0]
    assert req.full_url == "https://api.github.com/repos/o/r/contents/README.md?ref=main"
    assert req.headers["Authorization"] == "Bearer tok"
    # urllib.request.Request stores header names title-cased (e.g. User-agent).
    assert any(k.lower() == "user-agent" for k in req.headers)
    assert "abt-core/" in next(v for k, v in req.headers.items() if k.lower() == "user-agent")


def test_fetch_github_file_nested_path_keeps_slashes_in_url() -> None:
    raw_md = "x"
    b64 = base64.b64encode(raw_md.encode("utf-8")).decode("ascii")
    cm = _mock_urlopen_response({"type": "file", "encoding": "base64", "content": b64})
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=cm) as mock_open:
        fetch_github_file(repo="o/r", path="docs/README.md", ref="main", token_override="tok")
    req = mock_open.call_args[0][0]
    assert req.full_url == "https://api.github.com/repos/o/r/contents/docs/README.md?ref=main"


def test_fetch_github_file_rejects_repo_extra_slash() -> None:
    with pytest.raises(ValueError, match="exactly one owner/name"):
        fetch_github_file(repo="org/extra/segment", path="README.md", token_override="tok")


def test_fetch_github_file_rejects_repo_invalid_chars() -> None:
    with pytest.raises(ValueError, match="invalid characters"):
        fetch_github_file(repo="org/repo?inject=1", path="README.md", token_override="tok")


def test_fetch_github_file_403_message_mentions_rate_limit() -> None:
    from io import BytesIO
    from urllib.error import HTTPError

    body = b'{"message":"rate limited"}'
    err = HTTPError(
        "https://api.github.com/repos/o/r/contents/README.md",
        403,
        "Forbidden",
        hdrs={},
        fp=BytesIO(body),
    )
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=err):
        with pytest.raises(RuntimeError, match="403.*rate limit"):
            fetch_github_file(repo="o/r", path="README.md", token_override="tok")


def test_fetch_github_file_large_file_falls_back_to_download_url() -> None:
    """GitHub returns empty content + download_url for files > 1 MB; we should follow it."""
    raw_content = "# Large file\n" + "x" * 200
    # Simulate the API payload GitHub sends for oversized files
    api_payload = {
        "type": "file",
        "encoding": "none",
        "content": "",
        "download_url": "https://raw.githubusercontent.com/o/r/main/BIG.md",
    }
    api_cm = _mock_urlopen_response(api_payload)
    # Simulate the raw download response
    raw_cm = MagicMock()
    raw_cm.read.return_value = raw_content.encode("utf-8")
    raw_cm.__enter__.return_value = raw_cm
    raw_cm.__exit__.return_value = None

    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=[api_cm, raw_cm]):
        out = fetch_github_file(repo="o/r", path="BIG.md", token_override="tok")
    assert out == raw_content


def test_fetch_github_file_no_content_no_download_url_raises() -> None:
    """No base64 content and no download_url means symlink or unsupported encoding."""
    api_payload = {"type": "file", "encoding": "none", "content": "", "download_url": None}
    cm = _mock_urlopen_response(api_payload)
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=cm):
        with pytest.raises(RuntimeError, match="no download_url"):
            fetch_github_file(repo="o/r", path="link.md", token_override="tok")


def test_fetch_github_file_404_raises() -> None:
    from urllib.error import HTTPError

    err = HTTPError("https://api.github.com/repos/o/r/contents/missing", 404, "Not Found", hdrs={}, fp=None)  # type: ignore[arg-type]
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=err):
        with pytest.raises(RuntimeError, match="not found"):
            fetch_github_file(repo="o/r", path="missing", token_override="tok")


def test_fetch_file_wraps_heading() -> None:
    raw_md = "hello"
    b64 = base64.b64encode(raw_md.encode("utf-8")).decode("ascii")
    cm = _mock_urlopen_response({"type": "file", "encoding": "base64", "content": b64})
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=cm):
        out = fetch_file(repo="o/r", path="docs/README.md", token="tok")
    assert out == "# README.md\n\nhello"


def test_fetch_file_raises_when_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Earlier tests may leave an active runtime profile; reset before asserting credential failure."""
    from abt.exceptions import ProfileError
    from abt.runtime_context import reset_runtime

    reset_runtime()
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises((RuntimeError, ProfileError), match="not configured|No active profile"):
        fetch_file(repo="o/r", path="README.md")


class _RecordingServer:
    """Localhost HTTP server that records the Authorization header of every request it receives."""

    def __init__(self, respond: Callable[[str], tuple[int, dict[str, str], bytes]]) -> None:
        self.auth: list[str | None] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                owner.auth.append(self.headers.get("Authorization"))
                code, headers, body = respond(self.path)
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def other_host_url(self) -> str:
        # "localhost" is a different host from 127.0.0.1, so this is a different origin
        return f"http://localhost:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def foreign_server() -> Iterator[_RecordingServer]:
    srv = _RecordingServer(lambda path: (200, {}, b"foreign-body"))
    yield srv
    srv.close()


def _json(payload: object) -> tuple[int, dict[str, str], bytes]:
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


def test_file_download_url_on_foreign_host_is_refused_without_token(
    foreign_server: _RecordingServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _RecordingServer(
        lambda path: _json(
            {"type": "file", "encoding": "none", "content": "", "download_url": foreign_server.url + "/dl"}
        )
    )
    monkeypatch.setattr(github_client, "_GITHUB_API", api.other_host_url)
    try:
        with pytest.raises(RuntimeError, match="outside GitHub"):
            fetch_github_file(repo="o/r", path="big.md", token_override="tok")
    finally:
        api.close()
    assert foreign_server.auth == []


def test_directory_download_url_on_foreign_host_is_skipped_without_token(
    foreign_server: _RecordingServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = {"type": "file", "name": "a.md", "path": "d/a.md", "download_url": foreign_server.url + "/dl"}
    api = _RecordingServer(lambda path: _json([entry]))
    monkeypatch.setattr(github_client, "_GITHUB_API", api.other_host_url)
    try:
        assert fetch_github_directory(repo="o/r", path="d", token_override="tok") == {}
    finally:
        api.close()
    assert foreign_server.auth == []


_UNPARSABLE_URLS = ["https://api.github.com:bad/dl", "https://[bad/dl"]


@pytest.mark.parametrize("download_url", _UNPARSABLE_URLS)
def test_file_download_url_that_cannot_be_parsed_is_refused(download_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    api = _RecordingServer(
        lambda path: _json({"type": "file", "encoding": "none", "content": "", "download_url": download_url})
    )
    monkeypatch.setattr(github_client, "_GITHUB_API", api.other_host_url)
    try:
        with pytest.raises(RuntimeError, match="outside GitHub"):
            fetch_github_file(repo="o/r", path="big.md", token_override="tok")
    finally:
        api.close()


@pytest.mark.parametrize("download_url", _UNPARSABLE_URLS)
def test_directory_download_url_that_cannot_be_parsed_is_skipped(
    download_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = {"type": "file", "name": "a.md", "path": "d/a.md", "download_url": download_url}
    good = {
        "type": "file",
        "name": "b.md",
        "path": "d/b.md",
        "encoding": "base64",
        "content": base64.b64encode(b"ok").decode(),
    }
    api = _RecordingServer(lambda path: _json([bad, good]))
    monkeypatch.setattr(github_client, "_GITHUB_API", api.other_host_url)
    try:
        assert fetch_github_directory(repo="o/r", path="d", token_override="tok") == {"b.md": "ok"}
    finally:
        api.close()


def test_api_redirect_to_foreign_host_drops_token(
    foreign_server: _RecordingServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _RecordingServer(lambda path: (302, {"Location": foreign_server.url + "/x"}, b""))
    monkeypatch.setattr(github_client, "_GITHUB_API", api.other_host_url)
    try:
        with pytest.raises(RuntimeError):
            fetch_github_file(repo="o/r", path="x.md", token_override="tok")
    finally:
        api.close()
    # The redirect is followed (positive control), but without the credential.
    assert foreign_server.auth == [None]


def test_download_url_on_api_origin_still_receives_token(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, str] = {}

    def respond(path: str) -> tuple[int, dict[str, str], bytes]:
        if path.startswith("/dl"):
            return 200, {}, b"big-file-body"
        return _json({"type": "file", "encoding": "none", "content": "", "download_url": state["url"] + "/dl"})

    api = _RecordingServer(respond)
    state["url"] = api.url
    monkeypatch.setattr(github_client, "_GITHUB_API", api.url)
    try:
        assert fetch_github_file(repo="o/r", path="big.md", token_override="tok") == "big-file-body"
    finally:
        api.close()
    assert api.auth == ["Bearer tok", "Bearer tok"]


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://raw.githubusercontent.com/o/r/main/BIG.md", True),
        ("https://media.githubusercontent.com/media/o/r/main/BIG.bin", True),
        ("http://raw.githubusercontent.com/o/r/main/BIG.md", False),
        ("https://raw.githubusercontent.com.evil.example/o/r/main/BIG.md", False),
        ("https://evil.example/raw.githubusercontent.com/BIG.md", False),
        ("https://user@evil.example/BIG.md", False),
        ("https://api.github.com:bad/BIG.md", False),
        ("https://api.github.com:99999/BIG.md", False),
        ("https://[bad/BIG.md", False),
        ("https://raw.githubusercontent.com:443/o/r/main/BIG.md", True),
        ("https://raw.githubusercontent.com:8443/o/r/main/BIG.md", False),
        ("https://media.githubusercontent.com:8443/media/o/r/main/BIG.bin", False),
    ],
)
def test_is_github_download_url(url: str, allowed: bool) -> None:
    assert github_client._is_github_download_url(url) is allowed
