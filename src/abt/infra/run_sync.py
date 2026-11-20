"""Run coroutines from sync code when no asyncio event loop is active."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


def run_coro_sync[T](
    awaitable_factory: Callable[[], Awaitable[T]],
    *,
    err_if_loop: str,
) -> T:
    """Run a lazily-created awaitable with ``asyncio.run`` if no loop is running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable_factory())
    raise RuntimeError(err_if_loop)
