"""Turn one MCP source into LangChain tools (the single seam to the MCP client library).

Built on a plain FastMCP ``Client`` plus ``langchain.mcp.as_langchain_tool`` rather than
``langchain.mcp.MCPAdapter``: the adapter always advertises MCP elicitation and answers it with a
LangGraph ``interrupt()``, which a stateless watch run cannot resume. A plain client never advertises
it, so a server never asks.
"""

from __future__ import annotations

import json
import warnings
from datetime import timedelta
from typing import Any

from abt.log import get_logger

logger = get_logger(__name__)

_OAUTH = "oauth"  # `auth` value that selects FastMCP's OAuth flow (anything else is a bearer token)
_SUPPORTED_KEYS = {
    "http": {"transport", "url", "headers", "timeout", "sse_read_timeout", "auth"},
    "sse": {"transport", "url", "headers", "timeout", "sse_read_timeout", "auth"},
    "stdio": {"transport", "command", "args", "env", "cwd"},
}


async def _check_http_status(response: Any, *, passthrough: frozenset[int]) -> None:
    """Raise ``HTTPStatusError`` (status, URL, body) for a failed MCP ``POST``.

    ``mcp`` 2.x collapses every non-2xx reply that lacks a JSON-RPC error body (401, 403, 429, 5xx,
    including a plain ``{"message": "Unauthorized"}``) into ``MCPError("Server returned an error
    response")`` and drops the status, so an expired token is indistinguishable from an outage:
    retried instead of reported, and invisible to the model and to traces. A JSON-RPC error body is
    left to the SDK, which reads it only when the reply is ``application/json`` (a spec-correct server
    answers 4xx that way). Only ``POST`` is checked: a server without a ``GET`` stream answers 405.
    """
    if response.status_code < 400 or response.request.method != "POST" or response.status_code in passthrough:
        return
    if _is_era_probe(response.request):
        return
    body = await response.aread()
    if response.headers.get("content-type", "").lower().startswith("application/json") and _is_jsonrpc_error(body):
        return
    response.raise_for_status()


async def _raise_on_http_error(response: Any) -> None:
    await _check_http_status(response, passthrough=frozenset())


async def _raise_unless_unauthorized(response: Any) -> None:
    """Same, but a 401 is left to httpx's auth flow: response hooks run before it, and OAuth refreshes there."""
    await _check_http_status(response, passthrough=frozenset({401}))


def _is_era_probe(request: Any) -> bool:
    """``server/discover``: ``auto`` mode's probe for the modern protocol, which the SDK treats as a signal.

    A classic-handshake server rejects it with a 400 whose body can be anything (plain text, HTML, ``{"message": ...}``),
    and the SDK reads that rejection to fall back to ``initialize``. Raising here would turn a normal
    negotiation into a failed connection.
    """
    try:
        return b'"server/discover"' in bytes(request.content)
    except Exception:  # a streamed request body is not inspectable; treat it as an ordinary call
        return False


def _is_jsonrpc_error(body: bytes) -> bool:
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    return isinstance(parsed, dict) and "jsonrpc" in parsed and "error" in parsed


def http_client_factory(
    headers: dict[str, str] | None = None, timeout: Any = None, auth: Any = None, *, oauth: bool = False, **_: Any
) -> Any:
    """``httpx2`` client for MCP transports, with the HTTP-status hook attached."""
    # Private to `mcp`, but it is also what `fastmcp`'s own transports default to; test_mcp_adapter.py
    # fails on an upgrade that moves it.
    from mcp.shared._httpx_utils import create_mcp_http_client

    client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    client.event_hooks["response"].append(_raise_unless_unauthorized if oauth else _raise_on_http_error)
    return client


def _seconds(value: Any) -> float | None:
    return value.total_seconds() if isinstance(value, timedelta) else None if value is None else float(value)


def _http_timeout(client_config: dict[str, Any]) -> Any:
    """``httpx2.Timeout`` for the source's ``timeout`` / ``sse_read_timeout`` (MCP defaults: 30s / 300s)."""
    connect, read = _seconds(client_config.get("timeout")), _seconds(client_config.get("sse_read_timeout"))
    if connect is None and read is None:
        return None
    import httpx2
    from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

    return httpx2.Timeout(
        MCP_DEFAULT_TIMEOUT if connect is None else connect,
        read=MCP_DEFAULT_SSE_READ_TIMEOUT if read is None else read,
    )


def _transport_name(client_config: dict[str, Any]) -> str | None:
    """The declared transport, else inferred from ``command`` / ``url``."""
    declared = client_config.get("transport")
    if declared is not None:
        return str(declared)
    return "stdio" if "command" in client_config else "http" if "url" in client_config else None


def _build_transport(client_config: dict[str, Any]) -> Any:
    from fastmcp.client.transports import SSETransport, StdioTransport, StreamableHttpTransport

    name = _transport_name(client_config)
    if name not in _SUPPORTED_KEYS:
        hint = (
            " (WebSocket has no FastMCP transport; move the server to Streamable HTTP)" if name == "websocket" else ""
        )
        raise ValueError(f"unsupported MCP transport {name!r}; expected 'http', 'sse' or 'stdio'{hint}")

    if ignored := sorted(set(client_config) - _SUPPORTED_KEYS[name]):
        logger.warning("MCP %s source: ignoring unsupported option(s) %s", name, ", ".join(ignored))

    if name == "stdio":
        return StdioTransport(
            client_config["command"],
            list(client_config.get("args") or []),
            env=dict(client_config["env"]) if client_config.get("env") else None,
            cwd=str(client_config["cwd"]) if client_config.get("cwd") else None,
        )

    source_timeout = _http_timeout(client_config)
    source_auth = client_config.get("auth")
    if source_auth is not None and not isinstance(source_auth, str):
        logger.warning(
            "MCP %s source: ignoring `auth` of type %s (need a bearer token or 'oauth')", name, type(source_auth)
        )
        source_auth = None
    uses_oauth = source_auth == _OAUTH

    def factory(headers: dict[str, str] | None = None, timeout: Any = None, auth: Any = None, **kw: Any) -> Any:
        return http_client_factory(
            headers, timeout if source_timeout is None else source_timeout, auth, oauth=uses_oauth, **kw
        )

    kwargs: dict[str, Any] = {
        "headers": dict(client_config.get("headers") or {}),
        "auth": source_auth,
        "httpx_client_factory": factory,
    }
    if name == "sse":
        return SSETransport(client_config["url"], **kwargs)
    return StreamableHttpTransport(client_config["url"], **kwargs)


class McpToolSource:
    """One MCP server as a source of LangChain tools: ``await source.list_tools()``.

    The client keeps FastMCP's default ``auto`` handshake, which probes ``server/discover`` to learn whether
    the server speaks the stateless modern protocol or the classic ``initialize`` handshake. Each returned
    tool re-opens the client per call, so each call repeats that probe.
    """

    def __init__(self, client: Any) -> None:
        self.client = client

    async def list_tools(self) -> list[Any]:
        from langchain.mcp import as_langchain_tool

        # Converted while connected: tool metadata records the server's identity from the live session.
        # Each returned tool re-opens `client` per call, so it stays usable after this context exits.
        async with self.client:
            remote = await self.client.list_tools()
            return [await as_langchain_tool(tool, self.client) for tool in remote]


def build_mcp_adapter(client_config: dict[str, Any]) -> McpToolSource:
    """Return the tool source for one MCP source's ``client_config`` (``http``, ``sse`` or ``stdio``)."""
    from langchain_core._api import LangChainBetaWarning

    # `langchain.mcp` is beta and warns when used; the pin in pyproject.toml is the guard. Registered
    # here, not at import: langchain_core installs its own `default` filter for this category when
    # first imported, which would otherwise sit in front of ours.
    warnings.filterwarnings("ignore", category=LangChainBetaWarning, message=r".*`langchain\.mcp`.*")

    from fastmcp.client import Client

    return McpToolSource(Client(_build_transport(client_config)))
