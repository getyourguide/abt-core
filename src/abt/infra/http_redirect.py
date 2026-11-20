"""``urllib`` opener that does not forward caller-supplied headers to a different origin on redirect.

The standard library copies every request header to the request it issues after a 301/302/303,
whatever host the ``Location`` names. Headers come from user config and may carry any credential
(``Authorization``, ``X-Api-Key``, ...), so when the origin changes all are dropped except a fixed set of
benign ones (``User-Agent``, ``Accept``, ...). The one exception is a same-host ``http`` -> ``https``
upgrade on the default ports.
"""

from __future__ import annotations

import urllib.request
from typing import Any
from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Sent on every request regardless of origin: none of them carries a credential, and some hosts
# (GitHub's raw/media redirects) need them on the redirected request.
_BENIGN_HEADERS = frozenset({"user-agent", "accept", "accept-encoding", "x-github-api-version"})

Origin = tuple[str, str, int | None]


def parse_origin(url: str) -> Origin | None:
    """Scheme, host and port of *url* (an absent port meaning the scheme's default), or ``None`` if unparsable."""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        return scheme, (parts.hostname or "").lower(), parts.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:  # non-numeric or out-of-range port, malformed IPv6 literal
        return None


def same_origin(url: str, other: str) -> bool:
    """Whether both URLs share scheme, host and port; a URL that cannot be parsed shares no origin."""
    origin = parse_origin(url)
    return origin is not None and origin == parse_origin(other)


def _keeps_headers(old_url: str, new_url: str) -> bool:
    old, new = parse_origin(old_url), parse_origin(new_url)
    if old is None or new is None:
        return False
    # Upgrading to TLS exposes nothing the plain request had not already sent, and a server that
    # canonicalises http -> https would otherwise turn every configured credential into a 401.
    return old == new or (old[0] == "http" and old[2] == 80 and new == ("https", old[1], 443))


class _SameOriginHeadersRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        if parse_origin(new_req.full_url) is None:
            return None  # surfaces the redirect response as an HTTPError instead of a ValueError from the connection
        if not _keeps_headers(req.full_url, new_req.full_url):
            new_req.headers = {k: v for k, v in new_req.headers.items() if k.lower() in _BENIGN_HEADERS}
            new_req.unredirected_hdrs = {
                k: v for k, v in new_req.unredirected_hdrs.items() if k.lower() in _BENIGN_HEADERS
            }
        return new_req

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        try:
            return super().http_error_302(req, fp, code, msg, headers)
        except ValueError:  # urllib parses ``Location`` itself and raises on e.g. an unterminated IPv6 literal
            return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def urlopen_same_origin_headers(req: urllib.request.Request, *, timeout: float) -> Any:
    """Open ``req`` like ``urllib.request.urlopen``, dropping its headers on a cross-origin redirect."""
    opener = urllib.request.build_opener(_SameOriginHeadersRedirectHandler)
    return opener.open(req, timeout=timeout)  # URL comes from the project's own publish/loom config
