"""Shared Confluence client and text normalization helpers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

try:
    from bs4 import BeautifulSoup
except ModuleNotFoundError:  # optional dependency for confluence extra
    BeautifulSoup = None  # type: ignore[misc,assignment]

from abt.contracts.credentials import atlassian_triple
from abt.infra.config.settings import get_settings
from abt.integrations.atlassian.client import confluence_client
from abt.runtime_context import get_profile, get_project_config

if TYPE_CHECKING:
    from abt.profiles import ProfileTarget
    from abt.project import ProjectConfig


def _confluence_creds(profile: ProfileTarget | None = None) -> tuple[str, str, str]:
    prof = profile if profile is not None else get_profile()
    return atlassian_triple(prof.get_credentials("atlassian"))


def default_confluence_space(*, project_config: ProjectConfig | None = None) -> str:
    if project_config is not None:
        return project_config.confluence_space
    return get_project_config().confluence_space


def confluence_credentials_configured(*, profile: ProfileTarget | None = None) -> bool:
    url, user, tok = _confluence_creds(profile)
    return bool(url and user and tok)


def create_confluence_client(
    *,
    timeout: int | None = None,
    profile: ProfileTarget | None = None,
) -> Any:
    """Build a new Confluence client (no process-wide cache — avoids stale tokens and secret-bearing cache keys)."""
    prof = profile if profile is not None else get_profile()
    t = int(timeout if timeout is not None else get_settings().confluence_fetch_timeout_seconds)
    client, _url = confluence_client(prof.get_credentials("atlassian"), context="confluence context", timeout=t)
    return client


def extract_storage_text(html: str) -> str:
    if not html:
        return ""
    if BeautifulSoup is None:
        # Fallback for environments without bs4 installed.
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


def extract_page_text(page: dict) -> str:
    html = page.get("body", {}).get("storage", {}).get("value", "")
    return extract_storage_text(html)


def build_page_url(
    *,
    space: str,
    page_id: str,
    base_url: str | None = None,
    profile: ProfileTarget | None = None,
) -> str:
    root = base_url or _confluence_creds(profile)[0]
    return f"{root}/wiki/spaces/{space}/pages/{page_id}"
