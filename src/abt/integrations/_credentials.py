"""Credential resolution shared by every integration."""

from __future__ import annotations

from urllib.parse import urlsplit

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def resolve_credentials(credentials: dict[str, str] | None, namespace: str) -> dict[str, str]:
    """Explicit *credentials*, else the active profile's ``credentials.<namespace>`` block."""
    if credentials is not None:
        return credentials
    from abt.runtime_context import get_profile

    return get_profile().get_credentials(namespace)


def require_https(url: str, *, context: str) -> str:
    """Return *url*, raising if it names plain ``http`` on a non-loopback host.

    These endpoints receive an API token (Atlassian basic auth, a Databricks PAT) on every request; over ``http``
    it crosses the network in the clear. A bare host is left to the SDK, which adds ``https://``.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() == "http" and (parts.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError(f"{context}: {url!r} must use https://, since the API token is sent with every request.")
    return url


__all__ = ["require_https", "resolve_credentials"]
