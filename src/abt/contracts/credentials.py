"""Shared credential-shape helpers (zero abt.* deps).

These helpers express cross-cutting credential conventions used by both
adapters (Atlassian Cloud) and platform packages (sources, exposures) so
neither side needs to depend on the other. Kept in ``abt.contracts`` so
``abt.sources`` and ``abt.exposures`` don't need to reach into ``abt.adapters``.
"""

from __future__ import annotations

import os


def github_env_token_present() -> bool:
    """``True`` iff ``GITHUB_TOKEN`` or ``GH_TOKEN`` is set — the fallbacks ``get_github_token`` already uses
    when ``credentials.github.token`` is absent (e.g. env-only deployments with no profiles.yaml)."""
    return any(str(os.environ.get(v, "") or "").strip() for v in ("GITHUB_TOKEN", "GH_TOKEN"))


def atlassian_triple(creds: dict[str, str]) -> tuple[str, str, str]:
    """Site URL, user, token. Accepts ``url`` or ``server``, ``username`` or ``email``."""
    url = str(creds.get("url", "") or creds.get("server", "") or "").strip()
    user = str(creds.get("username", "") or creds.get("email", "") or "").strip()
    tok = str(creds.get("api_token", "") or "").strip()
    return url, user, tok


def atlassian_triple_complete(creds: dict[str, str]) -> bool:
    """``True`` iff :func:`atlassian_triple` returns non-empty URL, user, and token."""
    url, user, tok = atlassian_triple(creds)
    return bool(url and user and tok)


def email_credentials_complete(creds: dict[str, str]) -> bool:
    """``True`` iff ``host`` and ``from_address`` are both present (username/password optional)."""
    host = str(creds.get("host", "") or "").strip()
    from_address = str(creds.get("from_address", "") or "").strip()
    return bool(host and from_address)


__all__ = [
    "atlassian_triple",
    "atlassian_triple_complete",
    "email_credentials_complete",
    "github_env_token_present",
]
