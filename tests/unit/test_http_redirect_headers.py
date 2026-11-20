"""Configured HTTP headers must not follow a redirect to a different origin (loom loader, publish uploader)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from abt.infra.http_redirect import _SameOriginHeadersRedirectHandler
from abt.loom.loaders import HttpManifestLoader
from abt.publish.uploaders import HttpManifestUploader

_CREDENTIALS = {"Authorization": "Bearer fake-token", "X-Api-Key": "fake-key"}


class _Server:
    def __init__(self) -> None:
        self.received: list[dict[str, str]] = []
        self.redirect_to: str | None = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if self.path == "/start" and owner.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", owner.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                owner.received.append({k.title(): v for k, v in self.headers.items()})
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _serve

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def servers() -> Iterator[tuple[_Server, _Server]]:
    origin, other = _Server(), _Server()
    yield origin, other
    origin.close()
    other.close()


def _assert_credentials_absent(received: dict[str, str]) -> None:
    assert "Authorization" not in received
    assert "X-Api-Key" not in received


def test_loader_drops_headers_on_cross_origin_redirect(servers: tuple[_Server, _Server]) -> None:
    origin, other = servers
    origin.redirect_to = f"{other.url}/final"

    data = HttpManifestLoader().load({"url": f"{origin.url}/start", "headers": _CREDENTIALS})

    assert data == {"ok": True}
    assert len(other.received) == 1
    _assert_credentials_absent(other.received[0])


def test_cross_origin_redirect_keeps_only_benign_headers(servers: tuple[_Server, _Server]) -> None:
    origin, other = servers
    origin.redirect_to = f"{other.url}/final"
    benign = {"User-Agent": "abt-test", "Accept": "application/json", "X-GitHub-Api-Version": "2022-11-28"}

    HttpManifestLoader().load({"url": f"{origin.url}/start", "headers": {**_CREDENTIALS, **benign}})

    received = other.received[0]
    _assert_credentials_absent(received)
    assert {k.title(): received.get(k.title()) for k in benign} == {k.title(): v for k, v in benign.items()}


@pytest.mark.parametrize("location", ["https://host.test:bad/final", "https://[bad/final"])
def test_unparsable_redirect_location_surfaces_as_http_error(servers: tuple[_Server, _Server], location: str) -> None:
    origin, _ = servers
    origin.redirect_to = location

    with pytest.raises(HTTPError) as excinfo:
        HttpManifestLoader().load({"url": f"{origin.url}/start", "headers": _CREDENTIALS})

    assert excinfo.value.code == 302


def test_loader_keeps_headers_on_same_origin_redirect(servers: tuple[_Server, _Server]) -> None:
    origin, _ = servers
    origin.redirect_to = f"{origin.url}/final"

    HttpManifestLoader().load({"url": f"{origin.url}/start", "headers": _CREDENTIALS})

    assert origin.received[0]["Authorization"] == "Bearer fake-token"
    assert origin.received[0]["X-Api-Key"] == "fake-key"


def test_post_uploader_drops_headers_on_cross_origin_redirect(servers: tuple[_Server, _Server]) -> None:
    origin, other = servers
    origin.redirect_to = f"{other.url}/final"

    HttpManifestUploader().upload(b"{}", {"url": f"{origin.url}/start", "method": "POST", "headers": _CREDENTIALS})

    assert len(other.received) == 1
    _assert_credentials_absent(other.received[0])


def test_uploader_sends_headers_without_redirect(servers: tuple[_Server, _Server]) -> None:
    origin, _ = servers

    HttpManifestUploader().upload(b"{}", {"url": f"{origin.url}/direct", "method": "POST", "headers": _CREDENTIALS})

    assert origin.received[0]["Authorization"] == "Bearer fake-token"
    assert origin.received[0]["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    ("old", "new", "kept"),
    [
        ("http://artifacts.test/m.json", "https://artifacts.test/m.json", True),
        ("http://artifacts.test:80/m.json", "https://artifacts.test:443/m.json", True),
        ("https://artifacts.test/m.json", "http://artifacts.test/m.json", False),
        ("http://artifacts.test:8080/m.json", "https://artifacts.test:8443/m.json", False),
        ("http://artifacts.test/m.json", "https://other.test/m.json", False),
        ("http://artifacts.test/m.json", "https://artifacts.test:8443/m.json", False),
    ],
)
def test_scheme_change_keeps_headers_only_for_same_host_tls_upgrade(old: str, new: str, kept: bool) -> None:
    req = Request(old, headers=_CREDENTIALS)  # noqa: S310 - literal http(s) URLs from the parameters above

    redirected = _SameOriginHeadersRedirectHandler().redirect_request(req, None, 302, "Found", {}, new)

    assert (redirected.get_header("Authorization") == "Bearer fake-token") is kept
    assert (redirected.get_header("X-api-key") == "fake-key") is kept
