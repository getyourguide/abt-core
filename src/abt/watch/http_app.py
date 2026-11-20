"""Starlette app for ``abt watch consume --serve-api`` — health probe + agent invoke API.

With ``--serve-api`` the worker serves this ASGI app instead of the raw-TCP health server, so the same
process answers k8s probes and an authenticated cross-service agent-invocation API. This is the *producer* side of loom
``mode: remote``: a consumer's compiled remote tool calls these endpoints.

Wire protocol (matches :mod:`abt.loom.remote_tool`):
    POST /api/agents/{name}/invoke   {input, vars?, idempotency_key?} -> 202 {run_id, status_url}
    GET  /api/agents/{name}/runs/{run_id}                      -> {status, output, ...}
    POST /api/agents/{name}/runs/{run_id}/cancel               -> 200 {run_id, status} | 202 {run_id, status: running}
    GET  /health (also /)                                      -> the watch health payload

Submits are enqueued and polls read the Redis-backed run store (:class:`~abt.watch.invoke.QueueInvokeBackend`),
so any replica answers either. Only agents with ``access: public`` are invokable (same gate as loom import).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import secrets
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any

import orjson

from abt.exceptions import AbtError
from abt.log import get_logger
from abt.loom.invoke_protocol import CANCEL_PATH, HEALTH_PATH, INVOKE_PATH, RUN_PATH, STATUS_RUNNING, run_path
from abt.watch.invoke import InvokeBackend, InvokeBusy, InvokeUnavailable
from abt.watch.run_store import MAX_IDEMPOTENCY_KEY_LENGTH, IdempotencyConflict

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response

logger = get_logger(__name__)

_STARTUP_POLL_SECONDS = 0.05
#: Seconds uvicorn gets to finish its open requests once told to stop.
HTTP_STOP_TIMEOUT_SECONDS = 10.0

#: Readiness probe path: 200 only once this worker can actually run agents (liveness stays on ``/health``).
READY_PATH = "/ready"

#: Longest ``input`` accepted. The prompt goes to Redis and then to a model; an unbounded body is a memory and
#: cost lever for anyone holding the shared token.
MAX_INPUT_CHARS = 200_000
#: Most ``vars`` a caller may send; far above what a prompt template takes, low enough to bound the compile work.
MAX_VARS = 50
#: Request bodies above this are refused before they are read (a JSON body for ``MAX_INPUT_CHARS`` of text plus
#: escaping fits well inside it).
MAX_BODY_BYTES = 1_000_000


def _is_json(content_type: str) -> bool:
    """Whether a ``Content-Type`` header value is ``application/json``, parsed as RFC 2045 says (parameters,
    case and whitespace included)."""
    message = EmailMessage()
    message["content-type"] = content_type
    return message.get_content_type() == "application/json"


def _vars_error(raw: object) -> str | None:
    """Why *raw* is not a valid ``vars`` value, or ``None``. Values are strings only: they are substituted into a
    prompt as text, so ``true`` or ``1`` would need a coercion rule the caller cannot see."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        return "'vars' must be a JSON object of string values"
    if len(raw) > MAX_VARS:
        return f"'vars' must have at most {MAX_VARS} entries"
    if sum(len(k) + len(v) for k, v in raw.items()) > MAX_INPUT_CHARS:
        return f"'vars' must be at most {MAX_INPUT_CHARS} characters in total"
    return None


async def _read_limited(request: Request, limit: int) -> bytes | None:
    """The request body, or ``None`` once it exceeds *limit* bytes — counted as it streams in, so a chunked
    body (which has no ``Content-Length`` to check) cannot be buffered past the limit either."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def create_watch_app(
    health_status: Callable[[], tuple[int, dict[str, Any]]],
    *,
    backend: InvokeBackend,
    auth_token: str | None,
    allow_unauthenticated: bool = False,
    ready_status: Callable[[], tuple[int, dict[str, Any]]] | None = None,
) -> Starlette:
    """Build the worker's ASGI app: ``/health`` plus the invoke API served by *backend*.

    The invoke API runs agents on behalf of any caller that can reach the port, so it
    refuses to start without *auth_token* unless *allow_unauthenticated* is set explicitly.
    """
    from starlette.applications import Starlette
    from starlette.requests import ClientDisconnect
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    if not auth_token and not allow_unauthenticated:
        raise ValueError(
            "The invoke API requires a bearer token: it runs agents for any caller that can reach the port. "
            "Pass allow_unauthenticated=True to serve it without one."
        )

    def _authorized(request: Request) -> bool:
        if not auth_token:
            return True  # explicit allow_unauthenticated opt-in
        header = request.headers.get("authorization", "")
        # bytes, not str: compare_digest raises TypeError (a 500 for anyone who can reach the port) on non-ASCII str.
        return secrets.compare_digest(header.encode("latin-1"), f"Bearer {auth_token}".encode())

    def _unavailable(exc: InvokeUnavailable) -> Response:
        # 503, not 500: callers (loom remote tool included) retry 5xx, and the outage is transient.
        return JSONResponse({"error": str(exc)}, status_code=503, headers={"Retry-After": "5"})

    async def health(request: Request) -> Response:
        code, payload = health_status()
        return JSONResponse(payload, status_code=code)

    async def ready(request: Request) -> Response:
        code, payload = (ready_status or health_status)()
        return JSONResponse(payload, status_code=code)

    async def invoke(request: Request) -> Response:
        if not _authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        name = request.path_params["name"]
        # JSON only: a browser can send a text/plain POST cross-origin without a preflight.
        if not _is_json(request.headers.get("content-type", "")):
            return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
        try:
            raw = await _read_limited(request, MAX_BODY_BYTES)
        except ClientDisconnect:
            return JSONResponse({"error": "request body incomplete"}, status_code=400)
        if raw is None:
            return JSONResponse({"error": f"request body must be at most {MAX_BODY_BYTES} bytes"}, status_code=413)
        try:
            body = orjson.loads(raw)
        except ValueError:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        input_text = body.get("input", "")
        if isinstance(input_text, str) and len(input_text) > MAX_INPUT_CHARS:
            return JSONResponse({"error": f"'input' must be at most {MAX_INPUT_CHARS} characters"}, status_code=413)
        idem = body.get("idempotency_key")
        if not isinstance(input_text, str):
            return JSONResponse({"error": "'input' must be a string"}, status_code=400)
        if (vars_error := _vars_error(body.get("vars"))) is not None:
            return JSONResponse({"error": vars_error}, status_code=400)
        if idem is not None and not isinstance(idem, str):
            return JSONResponse({"error": "'idempotency_key' must be a string"}, status_code=400)
        if idem is not None and len(idem) > MAX_IDEMPOTENCY_KEY_LENGTH:
            return JSONResponse(
                {"error": f"'idempotency_key' must be at most {MAX_IDEMPOTENCY_KEY_LENGTH} characters"},
                status_code=400,
            )
        try:
            run_id = await backend.submit(name, input_text, idem, template_vars=body.get("vars") or None)
        except AbtError as exc:
            return JSONResponse({"error": str(exc), "code": exc.code}, status_code=400)
        except IdempotencyConflict as exc:
            return JSONResponse({"error": str(exc), "code": "E_IDEMPOTENCY_KEY_REUSED"}, status_code=422)
        except InvokeBusy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={"Retry-After": "30"})
        except InvokeUnavailable as exc:
            return _unavailable(exc)
        if run_id is None:
            # Mirror loom's access-denied shape for private/unknown agents.
            return JSONResponse(
                {
                    "error": f"agent '{name}' is not invokable (must exist with access: public)",
                    "code": "E_LOOM_ACCESS_DENIED",
                },
                status_code=403,
            )
        return JSONResponse({"run_id": run_id, "status_url": run_path(name, run_id)}, status_code=202)

    async def poll(request: Request) -> Response:
        if not _authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            payload = await backend.get(request.path_params["name"], request.path_params["run_id"])
        except InvokeUnavailable as exc:
            return _unavailable(exc)
        if payload is None:
            return JSONResponse({"error": "run not found"}, status_code=404)
        return JSONResponse(payload)

    async def cancel(request: Request) -> Response:
        if not _authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        run_id = request.path_params["run_id"]
        try:
            status = await backend.cancel(request.path_params["name"], run_id)
        except InvokeUnavailable as exc:
            return _unavailable(exc)
        if status is None:
            return JSONResponse({"error": "run not found"}, status_code=404)
        # 202: a worker still has to stop it, so the caller polls until it reads ``cancelled``.
        return JSONResponse({"run_id": run_id, "status": status}, status_code=202 if status == STATUS_RUNNING else 200)

    # "/" too: probes written for the raw health server (which answers any path) keep working.
    routes = [
        Route(HEALTH_PATH, health, methods=["GET"]),
        Route(READY_PATH, ready, methods=["GET"]),
        Route("/", health, methods=["GET"]),
        Route(INVOKE_PATH, invoke, methods=["POST"]),
        Route(RUN_PATH, poll, methods=["GET"]),
        Route(CANCEL_PATH, cancel, methods=["POST"]),
    ]
    logger.info("Watch: agent invoke API enabled (auth=%s)", "on" if auth_token else "OFF")
    return Starlette(routes=routes)


@functools.cache
def _embedded_server_type() -> type:
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise RuntimeError(
            "The invoke API requires the 'serve' extra. Install with: uv pip install 'abt-core[serve] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc

    class _EmbeddedServer(uvicorn.Server):
        # uvicorn's serve() installs its own SIGINT/SIGTERM handlers, which would stop the HTTP port the moment
        # the service is told to shut down — before in-flight runs have drained and while callers may still poll
        # them. The service owns signals and stops this server itself once it has drained.
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return _EmbeddedServer


class AsgiServer:
    """uvicorn serving an ASGI app as a task on the running loop, for a service that owns the process: it starts
    and stops the server itself, and keeps SIGINT/SIGTERM."""

    def __init__(self, app: Starlette, port: int, *, host: str = "0.0.0.0") -> None:  # noqa: S104
        import uvicorn

        self._port = port
        # All interfaces by default: a Kubernetes Service reaches the pod IP, not loopback.
        config = uvicorn.Config(app, host=host, port=port, log_level="warning")
        self._server = _embedded_server_type()(config)
        self._task: asyncio.Task[None] | None = None
        self._bound_port = 0

    @property
    def started(self) -> bool:
        return bool(self._server.started)

    @property
    def port(self) -> int:
        """The port actually bound (differs from the requested one when that was 0)."""
        return self._bound_port or self._port

    async def start(self) -> None:
        """Return once the server accepts connections; raise ``RuntimeError`` if it cannot (a taken port)."""
        self._task = asyncio.create_task(self._serve())
        while not self._server.started:
            if self._task.done():
                try:
                    self._task.result()
                except BaseException as exc:
                    raise RuntimeError(f"could not start the HTTP server on port {self._port}") from exc
                raise RuntimeError(f"the HTTP server on port {self._port} stopped during startup")
            await asyncio.sleep(_STARTUP_POLL_SECONDS)
        self._bound_port = int(self._server.servers[0].sockets[0].getsockname()[1])

    async def stop(self, *, timeout: float) -> None:
        """Ask the server to finish its open requests and exit, waiting up to *timeout* seconds."""
        self._server.should_exit = True
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=timeout)
        except TimeoutError:
            logger.warning("HTTP server did not stop within %.0fs", timeout)
        except asyncio.CancelledError:
            raise
        except BaseException:
            # SystemExit included (uvicorn exits that way): the caller's remaining shutdown must still run.
            logger.warning("HTTP server stopped with an error", exc_info=True)

    async def _serve(self) -> None:
        # uvicorn exits the process with SystemExit when it cannot bind, and asyncio re-raises that out of the
        # event loop itself rather than storing it on the task: convert it so the caller can handle it.
        try:
            await self._server.serve()
        except SystemExit as exc:
            raise RuntimeError(f"the HTTP server exited during startup (status {exc.code})") from exc
