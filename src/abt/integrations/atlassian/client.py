"""Jira / Confluence client factories — the one place either SDK client is constructed.

Every caller (agent tools, retrievers, the ``jira`` watch trigger, Jira/Confluence
sources, exposures and approval adapters) builds its client here, from the shared
``atlassian`` credentials namespace, with a request timeout.
"""

from __future__ import annotations

from typing import Any

from abt.contracts.credentials import atlassian_triple
from abt.integrations._credentials import require_https, resolve_credentials

#: Per-request timeout (seconds) for both SDK clients — without one a hung Atlassian
#: endpoint blocks the calling thread (and a watch poll / exposure) indefinitely.
ATLASSIAN_TIMEOUT_SECONDS = 30.0


def confluence_base_url(url: str) -> str:
    """Normalise a Confluence base URL for building page links.

    Page links are ``<base>/wiki/spaces/…``; strip trailing ``/wiki`` to avoid doubles.
    """
    stripped = url.rstrip("/")
    if stripped.endswith("/wiki"):
        stripped = stripped[: -len("/wiki")]
    return stripped


def atlassian_site(credentials: dict[str, str] | None, *, context: str) -> tuple[str, str, str]:
    """``(base_url, username, api_token)`` from *credentials* (or the profile's ``atlassian`` namespace).

    Accepts ``url``/``server`` and ``username``/``email``; the URL is returned without a
    trailing ``/wiki`` (Jira's client 404s on it; Confluence's re-adds it for Cloud).
    """
    url, username, api_token = atlassian_triple(resolve_credentials(credentials, "atlassian"))
    if not url:
        raise ValueError(
            f"{context}: credentials must include 'url'. "
            "Add an 'atlassian' namespace under credentials: in profiles.yaml."
        )
    return confluence_base_url(require_https(url, context=f"{context}: credentials.atlassian.url")), username, api_token


def jira_client(
    credentials: dict[str, str] | None, *, context: str, timeout: float = ATLASSIAN_TIMEOUT_SECONDS
) -> tuple[Any, str]:
    """Build a ``jira.JIRA`` client; returns ``(client, base_url)``."""
    try:
        from jira import JIRA  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Jira integration requires the 'jira' package. Install with: uv pip install 'abt-core[jira] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
    url, username, api_token = atlassian_site(credentials, context=context)
    auth = (username, api_token) if username and api_token else None
    return JIRA(server=url, basic_auth=auth, timeout=timeout), url


def confluence_client(
    credentials: dict[str, str] | None,
    *,
    context: str,
    cloud: bool = True,
    timeout: float = ATLASSIAN_TIMEOUT_SECONDS,
) -> tuple[Any, str]:
    """Build an ``atlassian.ConfluenceServer`` client; returns ``(client, base_url)``.

    ``ConfluenceServer`` is the SDK's REST v1 client (``cql``, ``get_page_by_id``, ``create_page``, …).
    Since ``atlassian-python-api`` 5 the ``Confluence(cloud=True)`` client is the v2 API and sends
    v1 calls such as ``cql`` to ``<site>/content/search`` (404), so Cloud is addressed as
    ``ConfluenceServer(<site>/wiki, cloud=True)``. The returned *base_url* never has ``/wiki``.
    """
    try:
        from atlassian import ConfluenceServer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Confluence requires the 'atlassian-python-api' package (>=5.0.5). "
            "Install with: uv pip install 'abt-core[confluence] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
    url, username, api_token = atlassian_site(credentials, context=context)
    api_url = f"{url}/wiki" if cloud else url
    client = ConfluenceServer(
        url=api_url, username=username or None, password=api_token or None, cloud=cloud, timeout=timeout
    )
    return client, url


__all__ = [
    "ATLASSIAN_TIMEOUT_SECONDS",
    "atlassian_site",
    "confluence_base_url",
    "confluence_client",
    "jira_client",
]
