"""Shared minimal TCP health-check server for K8s liveness/readiness probes.

Extracted once a third consumer (``LeaderElectedRunner``) needed the exact
same ~20-line pattern ``WatchRunner`` and ``WorkerRunner`` already
implemented independently.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

from abt.log import get_logger

logger = get_logger(__name__)

_READ_TIMEOUT_S = 5.0


async def serve_health(port: int, status_fn: Callable[[], tuple[int, dict[str, Any]]], *, name: str) -> asyncio.Server:
    """Bind a plain-HTTP health endpoint on ``port`` returning ``status_fn()``'s (code, payload)."""

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # The request bytes are read-and-discarded, never parsed — so a
            # client that connects and sends nothing (a raw TCP check, a
            # port scanner) must not be able to pin this task open forever.
            # Bounded wait, not skipping the read: still gives a well-behaved
            # HTTP client's request time to arrive before responding.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(reader.read(1024), timeout=_READ_TIMEOUT_S)
            code, payload = status_fn()
            body = json.dumps(payload).encode()
            writer.write(
                f"HTTP/1.1 {code} {'OK' if code == 200 else 'Service Unavailable'}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    # All interfaces on purpose: container liveness and readiness probes hit the pod IP. The endpoint is
    # unauthenticated, so deployments restrict it with a NetworkPolicy (see docs/guides/deploying-to-kubernetes.md).
    server = await asyncio.start_server(_handler, "0.0.0.0", port)  # noqa: S104 - probes reach the pod IP
    logger.info("%s: health endpoint listening on port %d", name, port)
    return server
