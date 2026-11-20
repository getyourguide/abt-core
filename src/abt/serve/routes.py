"""HTTP routes and SSE handlers for ``abt docs serve`` (Starlette)."""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import socket
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import orjson
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from abt.artifacts.io import load_manifest
from abt.commands.compile import workspace_manifest_path
from abt.contracts.steering import SteeringMessage, is_steerable, steer
from abt.infra.redaction import redact_sensitive_text
from abt.log import get_logger
from abt.profiles.models import ProfileTarget
from abt.project import ProjectContext
from abt.serve.confirmation_gate import AsyncQueueConfirmationGate
from abt.serve.conversation_store import ChatMessage, ConversationStore, _now_iso
from abt.serve.sse_sink import SSEStreamSink
from abt.site import DOCS_CSP_HEADER

logger = get_logger(__name__)

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})

# A framed docs page is same-origin with the API, so a hostile page could overlay the "Approve tool call"
# button; the CSP's frame-ancestors (and X-Frame-Options for older browsers) rule that out.
_SECURITY_HEADERS = (
    (b"content-security-policy", DOCS_CSP_HEADER.encode("latin-1")),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    # The page embeds the project's prompts and tool source; a shared proxy or CDN must not keep a copy.
    (b"cache-control", b"no-store"),
)


def is_loopback_bind(host: str) -> bool:
    name = host.strip("[]")
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _host_rejection(host_header: str, allowed_hosts: frozenset[str]) -> tuple[int, str] | None:
    """Refuse a request whose ``Host`` is not one this loopback-bound server is reached by.

    DNS rebinding points an attacker's hostname at 127.0.0.1, so the browser treats the local API as
    same-origin: ``Origin`` equals ``Host`` and the checks in :func:`_csrf_rejection` pass, including
    for ``GET``. Only the hostname the attacker cannot choose (``localhost``/the literal address) is trusted.
    """
    try:
        hostname = urlsplit(f"//{host_header}").hostname
    except ValueError:
        hostname = None
    if hostname not in allowed_hosts:
        return 403, "unexpected Host header"
    return None


def _csrf_rejection(method: str, headers: dict[str, str]) -> tuple[int, str] | None:
    """Why a state-changing ``/api`` request must be refused, or ``None`` if it may proceed.

    A cross-site page can send a "simple" ``POST`` (``text/plain`` body, no preflight) to
    ``localhost``. Requiring ``application/json`` forces a CORS preflight, which the server
    never answers; the ``Origin``/``Sec-Fetch-Site`` checks reject cross-origin callers outright.
    """
    if headers.get("sec-fetch-site") == "cross-site":
        return 403, "cross-site request refused"
    origin = headers.get("origin")
    if origin is not None:
        # Behind a reverse proxy that rewrites Host, the browser-facing host is in
        # X-Forwarded-Host (first hop when a chain of proxies appended to it).
        forwarded_host = headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
        if urlsplit(origin).netloc not in {headers.get("host", ""), forwarded_host} - {""}:
            return 403, "cross-origin request refused"
    if method in _BODY_METHODS:
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            return 415, "Content-Type must be application/json"
    return None


class _SameOriginApiGuard:
    """ASGI middleware: :func:`_host_rejection` on every request (when *allowed_hosts* is set) and
    :func:`_csrf_rejection` on state-changing ``/api/*`` requests."""

    def __init__(self, app: Any, allowed_hosts: frozenset[str] | None = None) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            rejection = _host_rejection(headers.get("host", ""), self.allowed_hosts) if self.allowed_hosts else None
            if rejection is None and scope["method"] in _UNSAFE_METHODS and scope["path"].startswith("/api/"):
                rejection = _csrf_rejection(scope["method"], headers)
            if rejection is not None:
                status, message = rejection
                await JSONResponse({"error": message}, status_code=status)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _DocsApp(Starlette):
    """Starlette app that adds :data:`_SECURITY_HEADERS` to every response.

    Wrapping the app instead of using ``Middleware`` also covers the 500 that Starlette's outermost
    ``ServerErrorMiddleware`` sends for an uncaught exception, and the Host-guard rejections.
    """

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                # Replace, not merge: a route's own Cache-Control (the SSE routes send no-cache) or CSP must not
                # weaken the policy, and the response must not carry the header twice.
                owned = {name for name, _ in _SECURITY_HEADERS}
                kept = [(name, value) for name, value in message.get("headers", []) if name.lower() not in owned]
                message = {**message, "headers": [*kept, *_SECURITY_HEADERS]}
            await send(message)

        await super().__call__(scope, receive, send_with_headers)


def _sse_json(obj: Any) -> str:
    return orjson.dumps(obj).decode()


_DOCS_AGENT_NAME = "__docs__"


def _build_docs_system_prompt(manifest: Any) -> str:
    """Build a rich system prompt from the manifest for the docs-assistant LLM mode."""
    project = getattr(manifest.metadata, "project_name", None) or "abt"
    lines = [
        f"You are a documentation assistant for the '{project}' project, built with the abt (Agent Build Tool) framework.",
        "You know the full project structure: agents, skills, context sources, and MCP integrations.",
        "Help users understand how agents work, find the right agent for a task, and navigate the project.",
        "Keep answers short and objective — 2-4 sentences max unless the user asks for detail. No filler, no pleasantries. Lead with the answer, not context.",
        "When referencing agents, use their exact names.",
        "",
        "## View Context",
        'Messages may start with [Context: viewing agent "name"].',
        "When present, the user is looking at that resource — answer about it without asking which one.",
        "",
        "## Agents",
    ]
    for name, ar in sorted(manifest.agents.items()):
        desc = (ar.description or "").strip()
        model = ar.model_id or manifest.metadata.default_model or ""
        deps = list(getattr(ar, "activates", []) or [])
        dep_str = f", calls: {', '.join(d.name for d in deps)}" if deps else ""
        lines.append(f"- **{name}** (model={model}{dep_str}): {desc or 'no description'}")
    if getattr(manifest, "skills", None):
        lines.extend(["", "## Skills"])
        for sk in sorted(manifest.skills, key=lambda s: s.name):
            desc = (sk.description or "").strip()
            kws = ", ".join(sk.keywords or [])
            lines.append(f"- **{sk.name}**: {desc or 'no description'}{(' [keywords: ' + kws) + ']' if kws else ''}")
    if getattr(manifest, "mcps", None):
        lines.extend(["", "## MCP Sources"])
        for m in sorted(manifest.mcps, key=lambda x: x.name):
            tool_names = ", ".join(t.name for t in (m.tools or []))
            lines.append(f"- **{m.name}** ({m.transport}): {tool_names or 'no tools listed'}")
    if getattr(manifest, "contexts", None):
        lines.extend(["", "## Context Resources"])
        for c in sorted(manifest.contexts, key=lambda x: x.name):
            lines.append(f"- **{c.name}** (provider={c.provider}, source={c.source})")
    return "\n".join(lines)


def _sse_line(event: str, data: str) -> bytes:
    # SSE: multiline data uses multiple "data:" lines; JSON is single line.
    return f"event: {event}\ndata: {data}\n\n".encode()


def _resolve_profile_for_serve(
    project_root: Path,
    *,
    target: str | None,
    profiles_dir: Path | None,
    inline: dict[str, Any] | ProfileTarget | None,
) -> ProfileTarget:
    """Resolve chat profile: optional in-memory dict / :class:`ProfileTarget`, else disk ``profiles.yaml``."""
    from abt.profiles import _publish_env, load_profile, load_profile_from_dict

    if inline is None:
        return load_profile(project_root, profiles_dir=profiles_dir, target=target)
    if isinstance(inline, ProfileTarget):
        _publish_env(inline.env)
        return inline
    return load_profile_from_dict(inline, publish_env=True)


def _usage_token_counts(usage: object) -> tuple[int, int]:
    """Normalize LangChain ``usage_metadata`` (object or dict) to (input_tokens, output_tokens)."""
    if usage is None:
        return 0, 0
    if isinstance(usage, dict):
        return (
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
        )
    return (
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
    )


def _prior_pairs_to_thread_context(prior_pairs: list[tuple[str, str]]) -> str:
    parts: list[str] = []
    for role, content in prior_pairs:
        label = "User" if role == "user" else "Assistant"
        parts.append(f"{label}: {content}")
    return "\n\n".join(parts)


async def _sse_stream_docs_assistant(
    *,
    root: Path,
    manifest: Any,
    target: str | None,
    profiles_dir: Path | None,
    inline_profile: dict[str, Any] | ProfileTarget | None,
    prior_pairs: list[tuple[str, str]],
    user_message: str,
    persist_assistant: Callable[[str, int, int], Awaitable[None]] | None = None,
) -> AsyncIterator[bytes]:
    """Stream docs-assistant tokens + final ``complete`` event (optional disk persist)."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from abt.llm_providers import create_model

    system_prompt = _build_docs_system_prompt(manifest)
    try:
        profile = _resolve_profile_for_serve(
            root,
            target=target,
            profiles_dir=profiles_dir,
            inline=inline_profile,
        )
        model_id = manifest.metadata.default_model or profile.model_id
        model = create_model(profile, model_id=model_id)
        lc_msgs: list[Any] = [SystemMessage(content=system_prompt)]
        for role, content in prior_pairs:
            if role == "user":
                lc_msgs.append(HumanMessage(content=content))
            else:
                lc_msgs.append(AIMessage(content=content))
        lc_msgs.append(HumanMessage(content=user_message))
        full_text = ""
        tokens_in = 0
        tokens_out = 0
        async for chunk in model.astream(lc_msgs):
            raw = chunk.content if hasattr(chunk, "content") else ""
            if isinstance(raw, list):
                token = "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in raw)
            else:
                token = str(raw) if raw else ""
            if token:
                full_text += token
                yield _sse_line("token", _sse_json({"t": token}))
            usage = getattr(chunk, "usage_metadata", None)
            if usage:
                u_in, u_out = _usage_token_counts(usage)
                tokens_in = max(tokens_in, u_in)
                tokens_out = max(tokens_out, u_out)
        if persist_assistant:
            await persist_assistant(full_text, tokens_in, tokens_out)
        yield _sse_line(
            "complete",
            _sse_json(
                {
                    "ok": True,
                    "error": "",
                    "text": full_text,
                    "input_tokens": tokens_in,
                    "output_tokens": tokens_out,
                }
            ),
        )
    except Exception as exc:
        logger.exception("docs chat failed")
        err = redact_sensitive_text(str(exc).strip() or type(exc).__name__)
        yield _sse_line("error", _sse_json({"message": err}))


async def _sse_stream_agent_chat(
    *,
    root: Path,
    manifest: Any,
    target: str | None,
    profiles_dir: Path | None,
    inline_profile: dict[str, Any] | ProfileTarget | None,
    agent_name: str,
    user_message: str,
    thread_context: str,
    thread_id: str,
    persist_assistant: Callable[[Any], Awaitable[None]] | None = None,
    confirmation_gates: dict[str, AsyncQueueConfirmationGate] | None = None,
    live_streams: dict[str, asyncio.Queue[tuple[str, Any]]] | None = None,
) -> AsyncIterator[bytes]:
    """Stream agent run via :class:`AgentBuildTool` (optional disk persist on result).

    While the run is in flight its event queue is listed in *live_streams* under *thread_id*, which is how
    :func:`_steer_running_chat` tells a message for a busy thread from the start of a new run.
    """
    from abt import AgentBuildTool

    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    sink = SSEStreamSink(queue)

    gate: AsyncQueueConfirmationGate | None = None
    if confirmation_gates is not None:
        if thread_id in confirmation_gates:
            yield _sse_line(
                "error",
                _sse_json(
                    {
                        "message": (
                            "Another run is already awaiting confirmation for this thread. "
                            "Please complete or cancel it before starting a new run."
                        )
                    },
                ),
            )
            return
        gate = AsyncQueueConfirmationGate(sink)
        confirmation_gates[thread_id] = gate

    # After the conflict check above: a refused request returns before the cleanup below and must not displace
    # the stream of the run that is already listed.
    if live_streams is not None:
        live_streams[thread_id] = queue

    async def runner() -> None:
        try:
            tool = AgentBuildTool(
                root,
                manifest=manifest,
                target=target,
                profiles_dir=profiles_dir,
                profile=inline_profile,
                publish_profile_env=True,
            )
            rr = await tool.run_by_name(
                agent_name,
                user_message,
                thread_context=thread_context or None,
                output_sink=sink,
                thread_id=thread_id,
                final_response=False,
                show_llm_output=True,
                confirmation_gate=gate,
            )
            await queue.put(("__result__", rr))
        except Exception as exc:
            logger.exception("chat run failed")
            await queue.put(("__exc__", exc))
        finally:
            await queue.put(("__done__", None))

    task = asyncio.create_task(runner())
    try:
        while True:
            ev, payload = await queue.get()
            if ev == "token":
                yield _sse_line("token", _sse_json({"t": payload}))
            elif ev == "progress":
                yield _sse_line("progress", _sse_json({"t": payload}))
            elif ev == "span_start":
                yield _sse_line("span_start", _sse_json(payload))
            elif ev == "span_end":
                yield _sse_line("span_end", _sse_json(payload))
            elif ev == "stop":
                if payload:
                    yield _sse_line("footnote", _sse_json({"t": payload}))
            elif ev == "confirmation_required":
                yield _sse_line("confirmation_required", _sse_json(payload))
            elif ev == "confirmation_resolved":
                yield _sse_line("confirmation_resolved", _sse_json(payload))
            elif ev == "steer_undelivered":
                yield _sse_line("steer_undelivered", _sse_json({"t": payload}))
            elif ev == "__result__":
                rr = payload
                text = (rr.text or "").strip()
                if persist_assistant:
                    await persist_assistant(rr)
                yield _sse_line(
                    "complete",
                    _sse_json(
                        {
                            "ok": bool(rr.ok),
                            "error": redact_sensitive_text(rr.error or ""),
                            "text": text,
                            "input_tokens": rr.input_tokens,
                            "output_tokens": rr.output_tokens,
                        },
                    ),
                )
            elif ev == "__exc__":
                err = redact_sensitive_text(str(payload).strip() or type(payload).__name__)
                yield _sse_line("error", _sse_json({"message": err}))
            elif ev == "__done__":
                break
    finally:
        # Cancel the runner first so any pending gate.request() futures unblock
        # before we remove the gate.  Without this, a /confirm POST that arrives
        # between the pop and the task's actual teardown would get a 404.
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("SSE runner task raised during cleanup", exc_info=True)
        if confirmation_gates is not None:
            confirmation_gates.pop(thread_id, None)
        if live_streams is not None and live_streams.get(thread_id) is queue:
            del live_streams[thread_id]


_BACKGROUND: set[asyncio.Future[Any]] = set()


def _spawn(coro: Awaitable[None]) -> None:
    # Held until done: the loop keeps only a weak reference to a task.
    task = asyncio.ensure_future(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    task.add_done_callback(_log_task_failure)


def _log_task_failure(task: asyncio.Future[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Steered message could not be stored", exc_info=task.exception())


#: How long a message for a thread whose run has started but not yet opened itself to steering waits for it.
_STEER_OPEN_WAIT_SECONDS = 2.0


async def _steer_running_chat(
    request: Request,
    thread_id: str,
    text: str,
    *,
    on_delivered: Callable[[], Awaitable[None]] | None = None,
) -> JSONResponse | None:
    """Hand *text* to the agent run in flight on *thread_id*; ``None`` when there is none to steer.

    The model sees the message at its next model call, and *on_delivered* then runs. A message the run ends
    without reading is reported on the run's own stream as ``steer_undelivered`` so the client can send it
    again as a new turn.
    """
    live_streams = getattr(request.app.state, "live_streams", {})
    queue = live_streams.get(thread_id)
    if queue is None:
        return None
    loop = asyncio.get_running_loop()
    # The stream is listed as soon as the response starts, the run opens itself a moment later (it loads the
    # agent first): a message in between is still for this run, and starting a second one would share its thread.
    deadline = loop.time() + _STEER_OPEN_WAIT_SECONDS
    while not is_steerable(thread_id):
        if live_streams.get(thread_id) is not queue or loop.time() >= deadline:
            return None
        await asyncio.sleep(0.05)

    def delivered() -> None:
        if on_delivered is not None:
            # The run reads the message on whichever thread it works on.
            loop.call_soon_threadsafe(_spawn, on_delivered())

    loop_thread = threading.get_ident()

    def undelivered() -> None:
        if threading.get_ident() == loop_thread:
            # Deferring it would queue it behind the run's own result and end-of-stream markers.
            queue.put_nowait(("steer_undelivered", text))
        else:
            loop.call_soon_threadsafe(queue.put_nowait, ("steer_undelivered", text))

    if not steer(thread_id, SteeringMessage(text, on_delivered=delivered, on_undelivered=undelivered)):
        return None
    return JSONResponse({"status": "steered"}, status_code=202)


def _chat_root(project_root: Path) -> Path:
    ctx = ProjectContext.from_root(project_root)
    return ctx.workspace / "target" / "chat"


def _manifest_path(project_root: Path) -> Path:
    ctx = ProjectContext.from_root(project_root)
    return workspace_manifest_path(ctx)


def _docs_index(project_root: Path) -> Path:
    ctx = ProjectContext.from_root(project_root)
    return ctx.workspace / "target" / "docs" / "index.html"


def _safe_asset_path(base: Path, rel: str) -> Path | None:
    """Resolve *rel* under *base*; return None if path escapes *base*."""
    try:
        resolved = (base / rel).resolve()
        base_resolved = base.resolve()
        if resolved == base_resolved or base_resolved in resolved.parents:
            return resolved
    except (OSError, ValueError):
        return None
    return None


async def _route_docs_asset(request: Request) -> FileResponse:
    root: Path = request.app.state.project_root
    rel = request.path_params["path"]
    asset = _safe_asset_path(root / "docs" / "assets", rel)
    if asset is None or not asset.is_file():
        raise HTTPException(404, "asset not found")
    return FileResponse(asset)


async def _route_favicon(request: Request) -> Response:
    return Response(status_code=204)


async def _route_index(request: Request) -> FileResponse:
    root: Path = request.app.state.project_root
    idx = _docs_index(root)
    if not idx.is_file():
        raise HTTPException(404, "Docs not found. Run `abt docs generate` first.")
    return FileResponse(idx)


async def _route_api_health(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "chat": True})


async def _route_api_agents(request: Request) -> JSONResponse:
    root: Path = request.app.state.project_root
    mp = _manifest_path(root)
    if not mp.is_file():
        raise HTTPException(503, "No manifest.json. Run `abt compile` or `abt docs generate`.")
    manifest = load_manifest(mp)
    agents = [
        {
            "name": name,
            "description": (ar.description or "").strip(),
            "model": ar.model_id or manifest.metadata.default_model or "",
            "tags": list(ar.tags),
        }
        for name, ar in sorted(manifest.agents.items(), key=lambda x: x[0])
    ]
    return JSONResponse({"agents": agents, "project_name": manifest.metadata.project_name})


async def _route_conversations_list(request: Request) -> JSONResponse:
    root: Path = request.app.state.project_root
    store = ConversationStore(_chat_root(root))
    rows = await store.list_conversations()
    return JSONResponse(
        {
            "conversations": [
                {
                    "id": r.id,
                    "agent_name": r.agent_name,
                    "mode": r.mode,
                    "title": r.title,
                    "created_at": r.created_at,
                }
                for r in rows
            ],
        },
    )


async def _route_conversations_create(request: Request) -> JSONResponse:
    root: Path = request.app.state.project_root
    body = await request.json()
    agent_name = str(body.get("agent_name") or "").strip()
    mode = str(body.get("mode") or "agent").strip().lower()
    if mode not in ("agent", "docs"):
        raise HTTPException(400, f"invalid conversation mode {mode!r}")
    # Empty agent_name → docs assistant (direct LLM with manifest context)
    if not agent_name or mode == "docs":
        agent_name = "__docs__"
        mode = "docs"
        title = "Docs assistant"
    else:
        title = agent_name
        mp_check = _manifest_path(root)
        if mp_check.is_file():
            man = load_manifest(mp_check)
            if agent_name not in man.agents:
                raise HTTPException(400, f"unknown agent {agent_name!r}")
    store = ConversationStore(_chat_root(root))
    row = await store.create(agent_name, mode=mode, title=title)
    return JSONResponse(
        {
            "id": row.id,
            "agent_name": row.agent_name,
            "mode": row.mode,
            "title": row.title,
            "created_at": row.created_at,
        },
    )


async def _route_conversations_delete(request: Request) -> JSONResponse:
    root: Path = request.app.state.project_root
    conv_id = request.path_params["id"]
    store = ConversationStore(_chat_root(root))
    if not await store.delete(conv_id):
        raise HTTPException(404, "conversation not found")
    return JSONResponse({"ok": True})


async def _route_conversations_history(request: Request) -> JSONResponse:
    root: Path = request.app.state.project_root
    conv_id = request.path_params["id"]
    store = ConversationStore(_chat_root(root))
    if await store.get_row(conv_id) is None:
        raise HTTPException(404, "conversation not found")
    msgs = await store.load_messages(conv_id)
    return JSONResponse(
        {
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    "timestamp": m.timestamp,
                    "tokens_in": m.tokens_in,
                    "tokens_out": m.tokens_out,
                }
                for m in msgs
            ],
        },
    )


async def _route_conversations_message(request: Request) -> Response:
    root: Path = request.app.state.project_root
    conv_id = request.path_params["id"]
    body = await request.json()
    user_message = str(body.get("message") or "").strip()
    if not user_message:
        raise HTTPException(400, "message required")

    store = ConversationStore(_chat_root(root))
    row = await store.get_row(conv_id)
    if row is None:
        raise HTTPException(404, "conversation not found")

    mp = _manifest_path(root)
    if not mp.is_file():
        raise HTTPException(503, "manifest missing")

    manifest = load_manifest(mp)
    if row.agent_name != _DOCS_AGENT_NAME and row.agent_name not in manifest.agents:
        raise HTTPException(400, f"unknown agent {row.agent_name!r}")

    target = getattr(request.app.state, "target", None)
    profiles_dir = getattr(request.app.state, "profiles_dir", None)
    inline_profile = getattr(request.app.state, "profile", None)

    user_msg = ChatMessage(role="user", content=user_message, timestamp=_now_iso())
    if row.agent_name != _DOCS_AGENT_NAME:
        # Stored once the agent has read it: one it never reads is sent again by the client as a new turn.
        steered = await _steer_running_chat(
            request, conv_id, user_message, on_delivered=partial(store.append_message, conv_id, user_msg)
        )
        if steered is not None:
            return steered
    await store.append_message(conv_id, user_msg)
    history = await store.load_messages(conv_id)
    prior_pairs = [(m.role, m.content) for m in history[:-1]]

    sse_headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    if row.agent_name == _DOCS_AGENT_NAME:

        async def _persist_doc(text: str, tin: int, tout: int) -> None:
            await store.append_message(
                conv_id,
                ChatMessage(
                    role="assistant",
                    content=text,
                    timestamp=_now_iso(),
                    tokens_in=tin,
                    tokens_out=tout,
                ),
            )

        return StreamingResponse(
            _sse_stream_docs_assistant(
                root=root,
                manifest=manifest,
                target=target,
                profiles_dir=profiles_dir,
                inline_profile=inline_profile,
                prior_pairs=prior_pairs,
                user_message=user_message,
                persist_assistant=_persist_doc,
            ),
            media_type="text/event-stream",
            headers=sse_headers,
        )

    if row.agent_name not in manifest.agents:
        raise HTTPException(400, f"unknown agent {row.agent_name!r}")

    async def _persist_agent(rr: Any) -> None:
        await store.append_message(
            conv_id,
            ChatMessage(
                role="assistant",
                content=(rr.text or "").strip(),
                timestamp=_now_iso(),
                tokens_in=int(rr.input_tokens or 0),
                tokens_out=int(rr.output_tokens or 0),
            ),
        )

    thread_ctx = await store.build_thread_context(conv_id)
    confirmation_gates: dict[str, AsyncQueueConfirmationGate] = getattr(request.app.state, "confirmation_gates", {})
    return StreamingResponse(
        _sse_stream_agent_chat(
            root=root,
            manifest=manifest,
            target=target,
            profiles_dir=profiles_dir,
            inline_profile=inline_profile,
            agent_name=row.agent_name,
            user_message=user_message,
            thread_context=thread_ctx,
            thread_id=conv_id,
            persist_assistant=_persist_agent,
            confirmation_gates=confirmation_gates,
            live_streams=getattr(request.app.state, "live_streams", {}),
        ),
        media_type="text/event-stream",
        headers=sse_headers,
    )


async def _route_api_chat_message(request: Request) -> Response:
    """Stateless chat turn: client sends full prior ``history`` + new ``message``; nothing is written to disk."""
    body = await request.json()
    user_message = str(body.get("message") or "").strip()
    if not user_message:
        raise HTTPException(400, "message required")

    history_raw = body.get("history")
    if history_raw is None:
        history_raw = []
    if not isinstance(history_raw, list):
        raise HTTPException(400, "history must be a list")
    prior_pairs: list[tuple[str, str]] = []
    for i, item in enumerate(history_raw):
        if not isinstance(item, dict):
            raise HTTPException(400, f"history[{i}] must be an object")
        role = str(item.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            raise HTTPException(400, f"invalid history role {role!r}")
        prior_pairs.append(("user" if role == "user" else "assistant", str(item.get("content") or "")))

    agent_name = str(body.get("agent_name") or "").strip()
    mode = str(body.get("mode") or "agent").strip().lower()
    if mode not in ("agent", "docs"):
        raise HTTPException(400, f"invalid conversation mode {mode!r}")
    if not agent_name or mode == "docs":
        effective_agent = _DOCS_AGENT_NAME
    else:
        effective_agent = agent_name

    root: Path = request.app.state.project_root
    mp = _manifest_path(root)
    if not mp.is_file():
        raise HTTPException(503, "manifest missing")
    manifest = load_manifest(mp)

    if effective_agent != _DOCS_AGENT_NAME and effective_agent not in manifest.agents:
        raise HTTPException(400, f"unknown agent {effective_agent!r}")

    target = getattr(request.app.state, "target", None)
    profiles_dir = getattr(request.app.state, "profiles_dir", None)
    inline_profile = getattr(request.app.state, "profile", None)
    thread_id = str(body.get("thread_id") or "").strip() or uuid.uuid4().hex

    sse_headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    if effective_agent == _DOCS_AGENT_NAME:
        return StreamingResponse(
            _sse_stream_docs_assistant(
                root=root,
                manifest=manifest,
                target=target,
                profiles_dir=profiles_dir,
                inline_profile=inline_profile,
                prior_pairs=prior_pairs,
                user_message=user_message,
                persist_assistant=None,
            ),
            media_type="text/event-stream",
            headers=sse_headers,
        )

    steered = await _steer_running_chat(request, thread_id, user_message)
    if steered is not None:
        return steered

    thread_ctx = _prior_pairs_to_thread_context(prior_pairs)
    confirmation_gates_stateless: dict[str, AsyncQueueConfirmationGate] = getattr(
        request.app.state, "confirmation_gates", {}
    )
    return StreamingResponse(
        _sse_stream_agent_chat(
            root=root,
            manifest=manifest,
            target=target,
            profiles_dir=profiles_dir,
            inline_profile=inline_profile,
            agent_name=effective_agent,
            user_message=user_message,
            thread_context=thread_ctx,
            thread_id=thread_id,
            persist_assistant=None,
            confirmation_gates=confirmation_gates_stateless,
            live_streams=getattr(request.app.state, "live_streams", {}),
        ),
        media_type="text/event-stream",
        headers=sse_headers,
    )


async def _route_confirm(request: Request) -> JSONResponse:
    """Resolve a pending tool-call confirmation for a conversation.

    Body: ``{"request_id": str, "approved": bool}``.
    Returns 404 when there is no active run for *id*, 409 when the
    ``request_id`` is unknown or already resolved.
    """
    conv_id = request.path_params["id"]
    body = await request.json()
    request_id = str(body.get("request_id") or "").strip()
    if not request_id:
        raise HTTPException(400, "request_id required")
    approved_raw = body.get("approved")
    if not isinstance(approved_raw, bool):
        raise HTTPException(400, "'approved' must be a JSON boolean (true or false)")
    approved = approved_raw
    gates: dict[str, AsyncQueueConfirmationGate] = getattr(request.app.state, "confirmation_gates", {})
    gate = gates.get(conv_id)
    if gate is None:
        raise HTTPException(404, "no active run with pending confirmations for this conversation")
    if not gate.resolve(request_id, approved=approved):
        raise HTTPException(409, "request_id unknown or already resolved")
    return JSONResponse({"ok": True})


def create_docs_app(
    project_root: Path,
    *,
    target: str | None = None,
    profiles_dir: Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    host: str | None = None,
) -> Starlette:
    """ASGI app serving ``target/docs/index.html`` and chat API under ``/api/*``.

    *host* is the address the server is bound to. When it is a loopback address, requests whose
    ``Host`` header is not ``localhost`` or that address are refused (DNS rebinding). ``None`` or a
    non-loopback bind (containers, Kubernetes) skips the check, since the public hostname is unknown.

    *profile* is optional. When set, it must be either:

    - A mapping with the same shape as a single ``outputs.<name>`` block in ``profiles.yaml``
      (passed to :func:`~abt.profiles.load_profile_from_dict`), or
    - An already-resolved :class:`~abt.profiles.models.ProfileTarget`.

    When ``None`` (default), chat loads credentials from ``profiles.yaml`` like the CLI.
    """
    routes = [
        Route("/", _route_index, methods=["GET"]),
        Route("/docs/assets/{path:path}", _route_docs_asset, methods=["GET"]),
        Route("/favicon.ico", _route_favicon, methods=["GET"]),
        Route("/api/health", _route_api_health, methods=["GET"]),
        Route("/api/agents", _route_api_agents, methods=["GET"]),
        Route("/api/chat/message", _route_api_chat_message, methods=["POST"]),
        Route("/api/conversations", _route_conversations_list, methods=["GET"]),
        Route("/api/conversations", _route_conversations_create, methods=["POST"]),
        Route("/api/conversations/{id}", _route_conversations_delete, methods=["DELETE"]),
        Route("/api/conversations/{id}/history", _route_conversations_history, methods=["GET"]),
        Route("/api/conversations/{id}/message", _route_conversations_message, methods=["POST"]),
        Route("/api/conversations/{id}/confirm", _route_confirm, methods=["POST"]),
    ]

    allowed_hosts = (_LOOPBACK_HOSTNAMES | {host.strip("[]")}) if host is not None and is_loopback_bind(host) else None
    app = _DocsApp(routes=routes, middleware=[Middleware(_SameOriginApiGuard, allowed_hosts=allowed_hosts)])
    app.state.project_root = project_root.resolve()
    app.state.target = target
    app.state.profiles_dir = Path(profiles_dir).resolve() if profiles_dir else None
    app.state.profile = profile
    app.state.confirmation_gates: dict[str, AsyncQueueConfirmationGate] = {}
    app.state.live_streams: dict[str, asyncio.Queue[tuple[str, Any]]] = {}
    return app


def _probe_bind(host: str, port: int) -> None:
    """Raise ``OSError(EADDRINUSE)`` when any address *host* resolves to is taken, as uvicorn binds them all.

    Another failure, such as no IPv6 on this machine, is left for uvicorn to report.
    """
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        try:
            with socket.socket(family, kind, proto) as probe:
                # On Windows SO_REUSEADDR lets a second socket bind a port that is already listening.
                if sys.platform != "win32":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(address)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise


async def run_docs_server(
    project_root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    target: str | None = None,
    profiles_dir: Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
) -> None:
    import uvicorn

    app = create_docs_app(
        project_root,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        host=host,
    )
    # uvicorn logs a failed bind and exits the process with code 3 instead of raising, so probe first to give
    # the caller an OSError (EADDRINUSE) it can report.
    _probe_bind(host, port)
    config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server = uvicorn.Server(config)
    await server.serve()
