"""Ask Databricks Genie One via the Genie MCP server on Unity AI Gateway.

Auth reuses :func:`get_databricks_client`, so every credential mode abt already supports (PAT,
OAuth M2M, CLI profile, OIDC) works unchanged -- the SDK's ``Config.authenticate()`` hands us the
bearer headers. Transport is the FastMCP streamable-http client that ships with ``langchain[mcp]``;
no extra dependency.

The default endpoint is the Unity AI Gateway Genie MCP server,
``/ai-gateway/mcp-services/system.ai.genie_one_mcp?o=<workspace-id>``. ``ABT_DATABRICKS_GENIE_MCP_URL``
replaces the whole URL.

Server contract (probed 2026-09-07; unchanged on the gateway endpoint per Databricks' migration notice):

- ``genie_ask(question, conversation_id?)`` -> ``{conversation_id, response_id, status}``
- ``genie_poll_response(conversation_id, response_id)`` -> ``structuredContent`` with ``status``,
  ``final_answer``, ``deep_link``, ``query_items[].item_id`` plus a markdown ``content`` body
- ``genie_get_query_result(conversation_id, response_id, item_id)`` -> columns/rows for one query
- ``genie_cancel_response(conversation_id)``

The single-space server (``/api/2.0/mcp/genie/{space_id}``) exposes differently named tools
(``query_space_<id>``/``poll_response_<id>``) and is intentionally not supported here.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from abt.infra.exception_root_cause import extract_root_cause
from abt.infra.run_sync import run_coro_sync
from abt.integrations._resilience import IntegrationError, integration_error_from_http_status
from abt.integrations.databricks.client import get_databricks_client

_TOOL_ASK = "genie_ask"
_TOOL_POLL = "genie_poll_response"
_TOOL_RESULT = "genie_get_query_result"
_TOOL_CANCEL = "genie_cancel_response"

_POLL_INTERVAL_SECONDS = 2.0
_DEFAULT_POLL_TIMEOUT_SECONDS = 300.0
_IN_PROGRESS = "in_progress"
# Documented terminal statuses (probed 2026-09-07) plus the cancel spelling variants. Anything else that is
# not ``in_progress`` is treated as still running and bounded by ``poll_timeout_seconds``.
_TERMINAL = frozenset({"completed", "incomplete", "failed", "cancelled", "canceled"})
# Statuses where Genie may have run SQL worth fetching (``incomplete`` = partial answer, still has items).
_HAS_RESULTS = frozenset({"completed", "incomplete"})
_GATEWAY_PATH = "/ai-gateway/mcp-services/system.ai.genie_one_mcp"
_URL_OVERRIDE_ENV = "ABT_DATABRICKS_GENIE_MCP_URL"
_PREVIEW_HINT = (
    "Genie MCP endpoint unavailable. Enable the 'Managed MCP Servers' workspace preview and make sure the "
    "credential can EXECUTE system.ai.genie_one_mcp."
)
_AUTH_HINT = (
    "Databricks rejected the credential (expired or invalid token, or missing the `ai-gateway` OAuth scope). "
    "Refresh it and retry."
)
# Server embeds `<!-- agent: ... -->` directives for chat hosts; they carry no data for our caller.
_AGENT_COMMENT_RE = re.compile(r"<!--\s*agent:.*?-->\s*", re.DOTALL)


def _url_override() -> str:
    # Lets a deployment point at another endpoint without a release.
    return os.environ.get(_URL_OVERRIDE_ENV, "").strip()


def genie_mcp_url(host: str, *, workspace_id: str | None = None) -> str:
    override = _url_override()
    if override:
        return override
    url = f"{host.rstrip('/')}{_GATEWAY_PATH}"
    return f"{url}?o={workspace_id}" if workspace_id else url


@asynccontextmanager
async def _open_session(url: str, headers: dict[str, str]) -> AsyncIterator[Any]:
    from abt.mcps.adapter import build_mcp_adapter

    source = build_mcp_adapter({"transport": "http", "url": url, "headers": headers, "timeout": 60})
    async with source.client as client:
        yield client


def _text(result: Any) -> str:
    parts = [getattr(c, "text", "") for c in (getattr(result, "content", None) or [])]
    return "\n".join(p for p in parts if p).strip()


def _payload(result: Any) -> dict[str, Any]:
    """``structuredContent`` first; fall back to JSON parsed from the text body; else ``{}``."""
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    raw = _text(result)
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _check_tool_error(result: Any, tool: str) -> None:
    if getattr(result, "is_error", False):
        raise IntegrationError(f"genie mcp {tool}: {_text(result) or 'tool returned isError'}")


async def _call(session: Any, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    """Call one server tool; return ``(payload, text_body, status)`` with ``isError`` mapped to an exception."""
    res = await session.call_tool(tool, args, raise_on_error=False)
    _check_tool_error(res, tool)
    p = _payload(res)
    return p, _text(res), str(p.get("status") or "").lower()


async def _fetch_query_results(session: Any, ids: dict[str, Any], p: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in p.get("query_items") or []:
        item_id = item.get("item_id") if isinstance(item, dict) else None
        if not item_id:
            continue
        try:
            qp, qtext, _ = await _call(session, _TOOL_RESULT, {**ids, "item_id": item_id})
        except IntegrationError as exc:
            # Keep the answer we already have; report the one result that failed (expired, too large, ...).
            out.append(f"[ERROR] {exc}")
            continue
        out.append(qtext or json.dumps(qp, indent=1))
    return out


async def _poll_until_terminal(
    session: Any,
    ids: dict[str, Any],
    *,
    status: str,
    p: dict[str, Any],
    body: str,
    poll_timeout_seconds: float,
) -> tuple[dict[str, Any], str, str, bool]:
    """Poll while ``in_progress``; return ``(payload, body, status, timed_out)``."""
    deadline = time.monotonic() + poll_timeout_seconds
    while status and status not in _TERMINAL:
        if time.monotonic() >= deadline:
            return p, body, status, True
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        p, body, new_status = await _call(session, _TOOL_POLL, ids)
        status = new_status or status
    return p, body, status, False


async def _run_mcp_flow(
    session: Any,
    *,
    question: str,
    conversation_id: str | None,
    poll_timeout_seconds: float,
) -> dict[str, Any]:
    args: dict[str, Any] = {"question": question}
    if conversation_id:
        args["conversation_id"] = conversation_id
    p, body, status = await _call(session, _TOOL_ASK, args)
    ids = {"conversation_id": p.get("conversation_id") or conversation_id, "response_id": p.get("response_id")}
    if not ids["conversation_id"] or not ids["response_id"]:
        # Streaming-capable hosts get the final answer inline with no IDs to poll. We asked without a
        # progressToken so IDs are expected; without them there is nothing to poll or fetch -- return
        # whatever the server said rather than calling poll/result with empty arguments.
        if status not in (_IN_PROGRESS, *(_TERMINAL - {"completed", "incomplete"})) and (body or p.get("final_answer")):
            return _result(ids, status, p, body, query_results=[], error=_status_error(status, p))
        raise IntegrationError(
            f"genie mcp {_TOOL_ASK}: response has no conversation_id/response_id "
            f"(status={status or 'unknown'}); cannot poll for the answer."
        )

    # A terminal ask reply normally carries the answer inline. If it doesn't (no final_answer / deep_link --
    # the text body may just echo the IDs JSON), one poll fetches the full rendered state; cheap, and it
    # covers server variants that only return IDs + status from genie_ask.
    if status in _TERMINAL and not p.get("final_answer") and not p.get("deep_link"):
        p, body, new_status = await _call(session, _TOOL_POLL, ids)
        status = new_status or status

    p, body, status, timed_out = await _poll_until_terminal(
        session, ids, status=status, p=p, body=body, poll_timeout_seconds=poll_timeout_seconds
    )

    error: str | None = None
    if timed_out:
        try:
            await session.call_tool(_TOOL_CANCEL, {"conversation_id": ids["conversation_id"]})
        except Exception:
            pass
        error = (
            f"Genie did not complete within {poll_timeout_seconds:g}s (last status: {status or 'unknown'}); "
            "the response was cancelled. Raise poll_timeout_seconds or narrow the question."
        )
    else:
        error = _status_error(status, p)

    query_results = await _fetch_query_results(session, ids, p) if status in _HAS_RESULTS else []
    return _result(ids, status, p, body, query_results=query_results, error=error)


def _status_error(status: str, p: dict[str, Any]) -> str | None:
    """Error text for terminal statuses that carry no usable answer (``failed``, ``cancelled``)."""
    if not status or status in _HAS_RESULTS:
        return None
    return str(p.get("error") or p.get("final_answer") or f"Genie reported status={status}")


def _result(
    ids: dict[str, Any],
    status: str,
    p: dict[str, Any],
    body: str,
    *,
    query_results: list[str],
    error: str | None,
) -> dict[str, Any]:
    return {
        "conversation_id": ids.get("conversation_id"),
        "response_id": ids.get("response_id"),
        "status": status or None,
        "final_answer": p.get("final_answer"),
        "deep_link": p.get("deep_link"),
        "body": _AGENT_COMMENT_RE.sub("", body).strip(),
        "query_results": query_results,
        "error": error,
    }


def _map_transport_error(exc: BaseException) -> IntegrationError | None:
    """Map MCP/HTTP transport failures to :class:`IntegrationError`; ``None`` for anything unrelated.

    The ``mcp`` SDK is on ``httpx2`` (not a subclass of ``httpx``) and anyio wraps everything in
    ``ExceptionGroup``s -- so walk to the root cause and accept both ``httpx`` flavours. A JSON-bodied
    404 still arrives as ``MCPError("Session terminated")`` (no status in the chain).
    """
    import httpx
    import httpx2
    from mcp.shared.exceptions import MCPError

    status_errors = (httpx.HTTPStatusError, httpx2.HTTPStatusError)
    transport_errors = (httpx.TransportError, httpx2.TransportError)

    root = extract_root_cause(exc)
    if isinstance(root, status_errors):
        code = root.response.status_code
        hint = _AUTH_HINT if code == 401 else _PREVIEW_HINT if code in (403, 404) else None
        return integration_error_from_http_status(f"genie mcp: HTTP {code}", code, hint=hint)
    if isinstance(root, MCPError) and "session terminated" in str(root).lower():
        return integration_error_from_http_status(
            "genie mcp: server rejected the session (HTTP 404)", 404, hint=_PREVIEW_HINT
        )
    if isinstance(root, transport_errors):
        return IntegrationError(f"genie mcp: {root.__class__.__name__}: {root}", retryable=True)
    return None


def ask_genie(
    question: str,
    *,
    conversation_id: str | None = None,
    poll_timeout_seconds: float = _DEFAULT_POLL_TIMEOUT_SECONDS,
    credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
    text = question.strip()
    if not text:
        raise ValueError("question must not be empty")
    client = get_databricks_client(credentials)
    # The gateway URL carries the workspace id; resolving it costs a call only when the config lacks it,
    # and not at all when the override URL is in use.
    workspace_id = None if _url_override() else str(client.config.workspace_id or client.get_workspace_id())
    url = genie_mcp_url(str(client.config.host), workspace_id=workspace_id)
    headers = dict(client.config.authenticate())

    async def _go() -> dict[str, Any]:
        async with _open_session(url, headers) as session:
            return await _run_mcp_flow(
                session,
                question=text,
                conversation_id=conversation_id or None,
                poll_timeout_seconds=poll_timeout_seconds,
            )

    try:
        info = run_coro_sync(_go, err_if_loop="ask_genie must be called from sync code (tool thread)")
    except IntegrationError:
        raise
    except BaseException as exc:
        mapped = _map_transport_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    info["url"] = url
    return info


def format_genie_result_markdown(info: dict[str, Any]) -> str:
    lines = [
        "# Genie One answer",
        "",
        f"- **Status**: {info.get('status')}",
        f"- **conversation_id**: {info.get('conversation_id')} (pass back as conversation_id for follow-ups)",
    ]
    if info.get("deep_link"):
        lines.append(f"- **Explore in Databricks**: {info['deep_link']}")
    if info.get("error"):
        lines += ["", "## Error", "", str(info["error"])]
    answer = info.get("final_answer") or info.get("body")
    if answer:
        lines += ["", "## Answer", "", str(answer)]
    for i, qr in enumerate(info.get("query_results") or [], start=1):
        lines += ["", f"## Query result {i}", "", qr]
    return "\n".join(lines)


def ask_genie_markdown(
    question: str,
    *,
    conversation_id: str | None = None,
    poll_timeout_seconds: float = _DEFAULT_POLL_TIMEOUT_SECONDS,
    credentials: dict[str, str] | None = None,
) -> str:
    """Ask Genie One and return markdown (single choke point for the package tool)."""
    info = ask_genie(
        question,
        conversation_id=conversation_id,
        poll_timeout_seconds=poll_timeout_seconds,
        credentials=credentials,
    )
    return format_genie_result_markdown(info)


__all__ = ["ask_genie", "ask_genie_markdown", "format_genie_result_markdown", "genie_mcp_url"]
