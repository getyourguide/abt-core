"""Confluence exposure dispatcher."""

from __future__ import annotations

import html
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from abt.adapters._config import parse_bool
from abt.contracts.credentials import atlassian_triple_complete
from abt.core.orchestrator import RunResult
from abt.exposures.dispatcher import build_exposure_payload
from abt.exposures.dispatcher import exposure_dispatcher as _exposure_dispatcher
from abt.integrations.atlassian.client import confluence_client
from abt.log import get_logger

logger = get_logger(__name__)

_CONFLUENCE_BODY_LIMIT = 950_000
_WRITE_MODES = {"overwrite", "append"}
_ON_EXISTING_VALUES = {"overwrite", "fail"}
_APPEND_SEPARATOR = "\n<hr/>\n"


@contextmanager
def _quiet_atlassian_confluence_sdk_logs() -> Iterator[None]:
    """Silence noisy SDK logs only while dispatching a Confluence exposure (scoped, no import-time globals)."""
    atl = logging.getLogger("atlassian.confluence")
    prev = atl.level
    atl.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        atl.setLevel(prev)


def _truncate_if_needed(body: str) -> str:
    if len(body) <= _CONFLUENCE_BODY_LIMIT:
        return body
    logger.warning(
        "Confluence exposure body (%d chars) exceeds safe limit (%d). Truncating.",
        len(body),
        _CONFLUENCE_BODY_LIMIT,
    )
    marker = "\n\n[TRUNCATED — content exceeded Confluence page size limit]"
    return body[: _CONFLUENCE_BODY_LIMIT - len(marker)] + marker


def _prepare_body(body: str, representation: str) -> str:
    """Prepare the body string for the given Confluence representation.

    For ``storage`` (XHTML) format the plain-text content is HTML-escaped and
    wrapped in a ``<pre>`` block so that whitespace/newlines are preserved.
    For ``wiki`` format the content is passed through unchanged.
    """
    if representation == "storage":
        return f"<pre>{html.escape(body)}</pre>"
    return body


def _get_page_by_id(client: Any, page_id: str, *, include_body: bool = False) -> dict[str, Any]:
    """Fetch a page by ID; raise ValueError if not found."""
    expand = "version,title,space" + (",body.storage" if include_body else "")
    page = client.get_page_by_id(page_id=page_id, expand=expand)
    if not page:
        raise ValueError(
            f"Confluence page '{page_id}' not found. Verify the page_id and that the account has read access."
        )
    return page


def _existing_storage_body(page: dict[str, Any]) -> str:
    body = ((page or {}).get("body") or {}).get("storage") or {}
    return str(body.get("value", "") or "")


def _current_version(page: dict[str, Any]) -> int:
    try:
        return int(page["version"]["number"])
    except (KeyError, TypeError, ValueError):
        return 1


def _parse_parent_path(raw: Any) -> list[str]:
    """Accept a slash-separated string or a list; return a list of stripped non-empty titles."""
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(s).strip() for s in raw if str(s).strip()]
    return [p.strip() for p in str(raw).split("/") if p.strip()]


def _find_page_by_title(client: Any, space_key: str, title: str, *, expand: str) -> dict[str, Any] | None:
    """First page titled *title* in *space_key*, or None.

    The SDK's ``get_page_by_title`` returns the raw ``{"results": [...]}`` response (an empty
    ``results`` is still a truthy dict), so unwrap it here instead of testing it for truthiness.
    """
    response = client.get_page_by_title(space_key, title, expand=expand)
    if isinstance(response, dict) and "results" in response:
        results = response["results"]
        return results[0] if results else None
    return response or None


def _update_page_direct(
    client: Any,
    *,
    page_id: str,
    title: str,
    body: str,
    current_version: int,
    representation: str,
    minor_edit: bool,
    parent_id: str | None = None,
) -> None:
    """PUT /rest/api/content/{page_id} directly, using the version number we already hold.

    Bypasses the SDK's ``update_page()`` which internally re-fetches the version via
    ``history()`` — a call that logs ERROR and silently returns ``None`` on Confluence Cloud
    when the history endpoint behaves unexpectedly, masking the actual update failure.
    """
    data: dict[str, Any] = {
        "id": page_id,
        "type": "page",
        "title": title,
        "version": {"number": current_version + 1, "minorEdit": minor_edit},
        "body": {representation: {"value": body, "representation": representation}},
        "metadata": {"properties": {}},
    }
    if parent_id:
        data["ancestors"] = [{"type": "page", "id": parent_id}]
    result = client.put(f"rest/api/content/{page_id}", data=data, params={"status": "current"})
    # SDK's put/_response_handler can return None on JSON-parse failure even after a 2xx.
    # Treat that as a hard error so we never silently lose data.
    if result is None:
        raise RuntimeError(
            f"Confluence update_page returned None for page id={page_id!r}. "
            "The PUT may have failed; check Confluence for the current page state."
        )


def _resolve_or_create_path(
    client: Any,
    space_key: str,
    path_titles: list[str],
    *,
    create_parents: bool,
    representation: str,
) -> str | None:
    """Walk a list of page titles in *space_key*, returning the ID of the last page.

    If a page in the path does not exist and *create_parents* is True it is created
    (as an empty placeholder) under the previous page. If *create_parents* is False
    a ValueError is raised instead.

    Returns the page ID of the deepest resolved page, or None when *path_titles* is empty.
    """
    parent_id: str | None = None
    for title in path_titles:
        page = _find_page_by_title(client, space_key, title, expand="version,title")
        if page:
            parent_id = str(page["id"])
            logger.debug("Confluence: resolved path segment %r → id=%s", title, parent_id)
        else:
            if not create_parents:
                raise ValueError(
                    f"Confluence: parent page '{title}' not found in space '{space_key}'. "
                    "Set config.create_parents: true to create it automatically."
                )
            logger.warning("Confluence: creating missing parent page %r in space %r", title, space_key)
            created = client.create_page(
                space=space_key,
                title=title,
                body=_prepare_body("", representation),
                parent_id=parent_id,
                representation=representation,
            )
            if not created or not created.get("id"):
                raise RuntimeError(
                    f"Confluence create_page returned unexpected result for parent '{title}': {created!r}"
                )
            parent_id = str(created["id"])
            logger.debug("Confluence: created parent %r → id=%s", title, parent_id)
    return parent_id


def _upsert_page(
    client: Any,
    *,
    space_key: str,
    title: str,
    body: str,
    parent_id: str | None,
    representation: str,
    minor_edit: bool,
    existing: dict[str, Any] | None,
) -> tuple[str, str]:
    """Create or update a page by title; return (page_id, action) where action is 'created'|'updated'.

    *existing* is the page already looked up by the caller (or ``None`` if none was found) —
    avoids a second ``get_page_by_title`` round-trip for the fail/append checks.
    """
    if existing:
        page_id = str(existing["id"])
        logger.debug("Confluence: page %r exists (id=%s, v=%s) — updating", title, page_id, _current_version(existing))
        _update_page_direct(
            client,
            page_id=page_id,
            title=title,
            body=body,
            current_version=_current_version(existing),
            representation=representation,
            minor_edit=minor_edit,
            parent_id=parent_id,
        )
        return page_id, "updated"
    else:
        logger.debug("Confluence: page %r not found in space %r — creating", title, space_key)
        created = client.create_page(
            space=space_key,
            title=title,
            body=body,
            parent_id=parent_id,
            representation=representation,
        )
        if not created or not created.get("id"):
            raise RuntimeError(
                f"Confluence create_page returned unexpected result for '{title}': {created!r}. "
                "The POST may have failed; verify space key, parent page access, and content format."
            )
        return str(created["id"]), "created"


def _confluence_dispatch_impl(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    if not atlassian_triple_complete(credentials):
        raise ValueError(
            "Confluence dispatcher requires credentials.atlassian for Confluence Cloud: "
            "url or server, username or email, and api_token (self-hosted Confluence Server/DC is not supported)."
        )

    representation = str(config.get("representation", "storage") or "storage").strip().lower()
    if representation not in {"wiki", "storage"}:
        raise ValueError(
            f"Confluence dispatcher config.representation must be 'wiki' or 'storage', got {representation!r}"
        )

    minor_edit = parse_bool(config.get("minor_edit", False), field_name="minor_edit", owner="Confluence dispatcher")

    write_mode = str(config.get("write_mode", "overwrite") or "overwrite").strip().lower()
    if write_mode not in _WRITE_MODES:
        raise ValueError(
            f"Confluence dispatcher config.write_mode must be one of {sorted(_WRITE_MODES)}, got {write_mode!r}"
        )
    append = write_mode == "append"
    if append and representation != "storage":
        raise ValueError(
            "Confluence dispatcher config.write_mode: append requires representation: storage — "
            "wiki markup can't be safely concatenated with a page's already-converted stored HTML. "
            "Use representation: storage, or drop write_mode to overwrite."
        )

    on_existing = str(config.get("on_existing", "overwrite") or "overwrite").strip().lower()
    if on_existing not in _ON_EXISTING_VALUES:
        raise ValueError(
            f"Confluence dispatcher config.on_existing must be one of {sorted(_ON_EXISTING_VALUES)}, got {on_existing!r}"
        )

    raw_body = build_exposure_payload(result)
    new_body = _prepare_body(raw_body, representation)
    client, _url = confluence_client(credentials, context="confluence dispatcher")

    page_id_raw = str(config.get("page_id", "") or "").strip()
    space_key_raw = str(config.get("space_key", "") or "").strip()
    title_raw = str(config.get("title", "") or "").strip()

    if page_id_raw:
        # --- Mode A: update existing page by ID ---
        page = _get_page_by_id(client, page_id_raw, include_body=append)
        title = title_raw or str(page.get("title", "") or page_id_raw).strip()
        body = _existing_storage_body(page) + _APPEND_SEPARATOR + new_body if append else new_body
        body = _truncate_if_needed(body)
        _update_page_direct(
            client,
            page_id=page_id_raw,
            title=title,
            body=body,
            current_version=_current_version(page),
            representation=representation,
            minor_edit=minor_edit,
        )
        logger.info("Confluence exposure: updated page id=%r title=%r", page_id_raw, title)

    elif space_key_raw and title_raw:
        # --- Mode B: upsert by title ---
        # Check for an existing target page — and honor on_existing: fail — before touching
        # parent_path, so a "fail" run never creates placeholder parent pages as a side effect
        # of a dispatch that's about to error out.
        expand = "version,title" + (",body.storage" if append else "")
        existing = _find_page_by_title(client, space_key_raw, title_raw, expand=expand)
        if existing and on_existing == "fail":
            raise ValueError(
                f"Confluence page '{title_raw}' already exists in space '{space_key_raw}' "
                f"(id={existing.get('id')}). Set config.on_existing: overwrite to replace it, "
                "or choose a different title."
            )
        body = _existing_storage_body(existing) + _APPEND_SEPARATOR + new_body if append and existing else new_body
        body = _truncate_if_needed(body)

        create_parents = parse_bool(
            config.get("create_parents", False), field_name="create_parents", owner="Confluence dispatcher"
        )
        parent_path = _parse_parent_path(config.get("parent_path"))

        parent_id = _resolve_or_create_path(
            client,
            space_key_raw,
            parent_path,
            create_parents=create_parents,
            representation=representation,
        )

        page_id, action = _upsert_page(
            client,
            space_key=space_key_raw,
            title=title_raw,
            body=body,
            parent_id=parent_id,
            representation=representation,
            minor_edit=minor_edit,
            existing=existing,
        )
        logger.info(
            "Confluence exposure: %s page id=%r title=%r space=%r parent_id=%r",
            action,
            page_id,
            title_raw,
            space_key_raw,
            parent_id,
        )

    else:
        raise ValueError(
            "Confluence dispatcher requires either config.page_id (Mode A) "
            "or both config.space_key and config.title (Mode B)."
        )


@_exposure_dispatcher("confluence")
def confluence_dispatcher(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    """Write agent output to a Confluence page (create or overwrite).

    Two operating modes:

    **Mode A – update by ID** (supply ``page_id``):
    Fetches the existing page and replaces its body. The page must already exist.

    - ``page_id`` (required): numeric or string Confluence page ID.
    - ``title`` (optional): override the page title; when omitted the existing title is kept.

    **Mode B – upsert by title** (supply ``space_key`` + ``title``):
    Looks up the page by title in the given space. Creates it if absent, updates it if found.

    - ``space_key`` (required): Confluence space key, e.g. ``DA``.
    - ``title`` (required): page title used for lookup / creation.
    - ``parent_path`` (optional): slash-separated string or list of page titles forming the
      ancestor chain from the space root, e.g. ``"Data Platform"`` or
      ``"Data Platform/Analytics"``. Each segment is resolved in order.
    - ``create_parents`` (optional, default ``false``): when ``true``, any missing pages in
      *parent_path* are created as empty placeholder pages.

    **Shared optional config** (both modes):

    - ``representation``: ``"storage"`` (default, XHTML) or ``"wiki"`` (Confluence Wiki Markup).
      Plain-text output is automatically HTML-escaped when ``storage`` is used.
    - ``minor_edit``: ``true``/``false`` (default ``false``). Suppresses watcher notifications.
    - ``write_mode``: ``"overwrite"`` (default) replaces the page body entirely. ``"append"`` fetches
      the existing body and adds the new content after a ``<hr/>`` separator instead — requires
      ``representation: storage`` (wiki markup can't be safely concatenated with a page's
      already-converted stored HTML).
    - ``on_existing`` (Mode B only): ``"overwrite"`` (default) updates a page that already exists at
      that title. ``"fail"`` raises instead, so an automated run never silently overwrites a page it
      didn't create.

    **Deployment note:** This integration targets **Confluence Cloud** only (``cloud=True`` in the
    Atlassian client). Self-hosted Server/Data Center is not supported.
    """
    with _quiet_atlassian_confluence_sdk_logs():
        _confluence_dispatch_impl(result=result, config=config, credentials=credentials)


__all__ = ["confluence_dispatcher"]
