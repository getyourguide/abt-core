"""``tool_retry`` that does not repeat a tool call which may already have taken effect.

A tool that times out or drops the connection after the service applied a write has failed
*and* succeeded; calling it again acts twice (a second Slack post, a second Jira transition).
Only a tool known to be safe to repeat is retried on any transient error. Every other tool is
retried only when the failure happened before the request could reach the service.
"""

from __future__ import annotations

import socket
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import ToolRetryMiddleware
from langgraph.errors import GraphBubbleUp

from abt.infra.llm.tool_error_unwrap import is_transient_failure
from abt.infra.llm.tool_result_cache import DEFAULT_CACHEABLE_TOOLS

__all__ = ["IdempotentToolRetryMiddleware", "failed_before_send", "is_retry_safe"]


def _transport_errors() -> tuple[tuple[type[BaseException], ...], tuple[type[BaseException], ...]]:
    """``(pre_send, post_send)`` exception types, for ``httpx`` and for ``httpx2``.

    FastMCP's client raises ``httpx2`` errors, which are not subclasses of ``httpx``'s.
    """
    import httpx
    import httpx2

    # Connect-phase failures only: no bytes of the request were written.
    pre_send: tuple[type[BaseException], ...] = (ConnectionRefusedError, socket.gaierror)
    # The service may already have acted before these happened.
    post_send: tuple[type[BaseException], ...] = (
        TimeoutError,
        ConnectionResetError,
        ConnectionAbortedError,
        BrokenPipeError,
    )
    for lib in (httpx, httpx2):
        pre_send += (lib.ConnectError, lib.ConnectTimeout, lib.PoolTimeout)
        post_send += (lib.ReadTimeout, lib.WriteTimeout, lib.ReadError, lib.WriteError, lib.RemoteProtocolError)
    return pre_send, post_send


def failed_before_send(exc: BaseException) -> bool:
    """Whether *exc* (or a cause it wraps) means the request never reached the service.

    The chain is read outermost first and a post-send error ends the search: a tool that catches a
    connect failure and then calls a fallback endpoint leaves the first error as the ``__context__``
    of the second, which must not make the second look like it never left.
    """
    pre_send, post_send = _transport_errors()
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, post_send):
            return False
        if isinstance(current, pre_send):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def is_retry_safe(tool: Any) -> bool:
    """Whether repeating a call to *tool* cannot apply its effect twice.

    Fail-closed: a tool is safe only when it says so. A tool declares it with
    ``metadata={"idempotent": True}``; MCP tools carry the server's ``readOnlyHint`` /
    ``idempotentHint`` in their metadata; abt's built-in read tools are recognised by name.
    Everything else, including a missing tool, is treated as a write.
    """
    if tool is None:
        return False
    if getattr(tool, "name", None) in DEFAULT_CACHEABLE_TOOLS:
        return True
    metadata = getattr(tool, "metadata", None) or {}
    if metadata.get("idempotent") is True:
        return True
    annotations = ((metadata.get("mcp") or {}).get("tool") or {}).get("annotations") or {}
    return bool(annotations.get("read_only_hint") or annotations.get("idempotent_hint"))


class IdempotentToolRetryMiddleware(ToolRetryMiddleware):
    """:class:`ToolRetryMiddleware` that retries a non-idempotent tool only if it failed before send."""

    def __init__(self, *, retry_on: Callable[[Exception], bool], **kwargs: Any) -> None:
        super().__init__(retry_on=retry_on, **kwargs)
        self._transient = retry_on
        # Declines a post-send failure, so the delegate re-raises it after one attempt; the
        # wrappers below turn that into the configured `on_failure` outcome instead.
        self._pre_send_only = ToolRetryMiddleware(
            retry_on=lambda exc: retry_on(exc) and failed_before_send(exc), **kwargs
        )

    def _handle_failure(self, tool_name: str, tool_call_id: str | None, exc: Exception, attempts_made: int) -> Any:
        message = super()._handle_failure(tool_name, tool_call_id, exc, attempts_made)
        # `on_failure` formats the exception alone, so without this the model reads "transient, try
        # again" with no sign that the retries are already spent, re-issues the identical call, and
        # drops the source from its answer without saying so. A 4xx or bad-argument error is left
        # alone: there the right move is to correct the call, not to report the data as unavailable.
        if attempts_made > 1 and is_transient_failure(exc):
            message.content = (
                f"{message.content} Automatic retries are exhausted after {attempts_made} attempts; repeating "
                "the same call right away is unlikely to help. If you continue without this data, "
                "say in your answer that it was unavailable."
            )
        return message

    def _declined(self, request: Any, exc: Exception, attempts: int) -> Any:
        # An error `retry_on` rejects (a recursion limit) propagates untouched, as in the base class.
        if not self._transient(exc):
            raise exc
        name = request.tool.name if request.tool else request.tool_call["name"]
        # Straight to the base class: a write that failed after being sent may have taken effect, so
        # "unavailable" would be wrong for it.
        return super()._handle_failure(name, request.tool_call["id"], exc, attempts)

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        if is_retry_safe(request.tool):
            return super().wrap_tool_call(request, handler)
        attempts = 0

        def counted(req: Any) -> Any:
            nonlocal attempts
            attempts += 1
            return handler(req)

        try:
            return self._pre_send_only.wrap_tool_call(request, counted)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            return self._declined(request, exc, attempts)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        if is_retry_safe(request.tool):
            return await super().awrap_tool_call(request, handler)
        attempts = 0

        async def counted(req: Any) -> Any:
            nonlocal attempts
            attempts += 1
            return await handler(req)

        try:
            return await self._pre_send_only.awrap_tool_call(request, counted)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            return self._declined(request, exc, attempts)
