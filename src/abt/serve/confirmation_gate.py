"""AsyncQueueConfirmationGate — SSE-backed human-in-the-loop confirmation gate."""

from __future__ import annotations

import asyncio

from abt.contracts.confirmation import ConfirmationDecision, ConfirmationRequest
from abt.log import get_logger

_log = get_logger(__name__)

__all__ = ["AsyncQueueConfirmationGate"]


class AsyncQueueConfirmationGate:
    """Bridges a pending tool-call approval to an SSE stream.

    One asyncio :class:`~asyncio.Future` is created per pending request and
    stored in ``_pending``.  When the HTTP confirm endpoint calls
    :meth:`resolve`, the future is resolved and the awaiting ``request()``
    coroutine returns with the decision.  The gate also notifies the sink so
    the SSE stream can emit ``confirmation_required`` / ``confirmation_resolved``
    events to the browser.
    """

    def __init__(self, sink: object) -> None:
        # sink is typed as object to avoid a circular import; at runtime it is
        # always an SSEStreamSink (or any RunOutputSink implementation).
        self._sink = sink
        self._pending: dict[str, asyncio.Future[bool]] = {}

    async def request(self, req: ConfirmationRequest) -> ConfirmationDecision:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._pending[req.request_id] = fut
        try:
            self._sink.on_confirmation_request(req)  # type: ignore[attr-defined]
        except Exception:
            self._pending.pop(req.request_id, None)
            raise
        try:
            approved = await fut
        finally:
            self._pending.pop(req.request_id, None)
        return ConfirmationDecision(approved=approved)

    def notify_resolved(self, request_id: str, approved: bool) -> None:
        """Called by the middleware when ``asyncio.wait_for`` times out.

        ``request()`` is cancelled before it can emit ``on_confirmation_resolved``,
        so the middleware calls this to update the SSE stream's browser UI with the
        timeout outcome.
        """
        self._sink.on_confirmation_resolved(request_id, approved)  # type: ignore[attr-defined]

    def resolve(self, request_id: str, *, approved: bool) -> bool:
        """Resolve a pending request.

        Returns ``True`` if the future was resolved, ``False`` if the
        ``request_id`` is unknown or the future is already done (idempotent).
        """
        fut = self._pending.get(request_id)
        if fut is None or fut.done():
            return False
        fut.set_result(approved)
        try:
            self._sink.on_confirmation_resolved(request_id, approved)  # type: ignore[attr-defined]
        except Exception:
            _log.exception("sink.on_confirmation_resolved raised for request_id=%s", request_id)
        return True
