"""Fetch a single Confluence page as plain text (compile-time context)."""

from __future__ import annotations

from abt.adapters.confluence.client import (
    confluence_credentials_configured,
    create_confluence_client,
    default_confluence_space,
    extract_page_text,
)
from abt.log import get_logger

logger = get_logger(__name__)


def fetch_page(*, page_id: str, space: str | None = None) -> str:
    if not page_id.strip():
        raise ValueError("Confluence context requires page_id")
    if not confluence_credentials_configured():
        raise RuntimeError("Confluence credentials are not configured")
    resolved_space = (space or default_confluence_space() or "").strip()
    logger.debug(
        "Confluence context fetch page_id=%s space=%s",
        page_id.strip(),
        resolved_space or "(default)",
    )
    client = create_confluence_client()
    page = client.get_page_by_id(
        page_id=page_id.strip(),
        expand="body.storage,version,space,title",
    )
    text = extract_page_text(page)
    if not text.strip():
        raise RuntimeError(f"Confluence page {page_id!r} has no extractable text")
    title = page.get("title", page_id)
    return f"# {title}\n\n{text}"
