"""Fleet-wide model-call rate limit: one Redis counter shared by every worker.

Provider SDKs back off per client, so N workers hitting one quota still throttle each other into a
retry storm. This middleware admits at most ``requests_per_minute`` model calls per scope across the
whole fleet and makes the rest wait for the next window before they reach the provider.

A fixed window (``INCR`` plus ``PEXPIRE NX`` plus ``PTTL`` in one ``MULTI``) needs no Lua: not every
managed Redis allows scripting, and ``fakeredis`` does not implement ``EVAL`` (same constraint as
``abt.watch.queue``). The cost is that a window admits a burst of up to the limit at its start.

Redis trouble never fails a run: an unreachable Redis admits the call (like the dedup claim in
``abt.watch.queue``), because a missed limit costs a provider 429 the SDK already retries, while a
blocked run costs the job.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware

from abt.infra.observability.metrics import record_model_rate_limit_wait
from abt.log import get_logger

logger = get_logger(__name__)

_KEY_PREFIX = "abt:ratelimit:model:"
_WINDOW_MS = 60_000
#: Spreads the callers that wake together at a window boundary so they do not all re-claim at once.
_JITTER_SECONDS = 1.0
#: A claim is one round trip: past these it is already a failure, and a model call should not wait longer on it.
_REDIS_CONNECT_TIMEOUT_SECONDS = 1.0
_REDIS_TIMEOUT_SECONDS = 2.0
#: After a Redis failure, calls skip the limiter this long. Without it every call would pay the full
#: socket timeout against a blackholed Redis before failing open.
_REDIS_RETRY_AFTER_SECONDS = 30.0


def seconds_to_wait(count: int, limit: int, window_ttl_ms: int) -> float:
    """0 when the call that took slot *count* is admitted, else the time until the window resets."""
    if count <= limit:
        return 0.0
    return max(window_ttl_ms, 0) / 1000 + random.uniform(0, _JITTER_SECONDS)  # noqa: S311 - jitter, not security


class ModelRateLimitMiddleware(AgentMiddleware):
    """Gate each model call on the shared per-scope window."""

    def __init__(self, *, redis_url: str, scope: str, requests_per_minute: int, max_wait_seconds: float) -> None:
        super().__init__()
        self._url = redis_url
        self._key = f"{_KEY_PREFIX}{scope}"
        self._limit = requests_per_minute
        self._max_wait = max_wait_seconds
        self._redis_down = False
        self._skip_until = 0.0

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        await self._acquire()
        return await handler(request)

    def wrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        self._acquire_sync()
        return handler(request)

    async def _claim(self) -> tuple[int, int]:
        import redis.asyncio as aioredis

        # A client per claim: the middleware outlives no event loop, and an async client is bound to
        # the loop it first connected on. One connect is noise next to a multi-second model call.
        async with aioredis.Redis.from_url(
            self._url, socket_timeout=_REDIS_TIMEOUT_SECONDS, socket_connect_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS
        ) as client:
            async with client.pipeline(transaction=True) as pipe:
                pipe.incr(self._key)
                pipe.pexpire(self._key, _WINDOW_MS, nx=True)
                pipe.pttl(self._key)
                count, _, ttl_ms = await pipe.execute()
        return int(count), int(ttl_ms)

    def _claim_sync(self) -> tuple[int, int]:
        import redis

        with redis.Redis.from_url(
            self._url, socket_timeout=_REDIS_TIMEOUT_SECONDS, socket_connect_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS
        ) as client:
            pipe = client.pipeline(transaction=True)
            pipe.incr(self._key)
            pipe.pexpire(self._key, _WINDOW_MS, nx=True)
            pipe.pttl(self._key)
            count, _, ttl_ms = pipe.execute()
        return int(count), int(ttl_ms)

    async def _acquire(self) -> None:
        started = time.monotonic()
        slept = False
        while started >= self._skip_until:
            try:
                count, ttl_ms = await self._claim()
            except Exception:
                self._note_redis_failure()
                return
            wait = self._decide(count, ttl_ms, started)
            if wait is None:
                break
            await asyncio.sleep(wait)
            slept = True
        if slept:
            record_model_rate_limit_wait(time.monotonic() - started)

    def _acquire_sync(self) -> None:
        started = time.monotonic()
        slept = False
        while started >= self._skip_until:
            try:
                count, ttl_ms = self._claim_sync()
            except Exception:
                self._note_redis_failure()
                return
            wait = self._decide(count, ttl_ms, started)
            if wait is None:
                break
            time.sleep(wait)
            slept = True
        if slept:
            record_model_rate_limit_wait(time.monotonic() - started)

    def _decide(self, count: int, ttl_ms: int, started: float) -> float | None:
        """Seconds to sleep before claiming again, or ``None`` to let the call through."""
        self._redis_down = False
        wait = seconds_to_wait(count, self._limit, ttl_ms)
        if wait == 0.0:
            return None
        if time.monotonic() + wait - started > self._max_wait:
            logger.warning(
                "model_rate_limit: waited %.0fs without a slot (limit %d/min on %s); sending the call anyway",
                time.monotonic() - started,
                self._limit,
                self._key,
            )
            return None
        return wait

    def _note_redis_failure(self) -> None:
        if not self._redis_down:
            logger.warning("model_rate_limit: Redis unreachable, model calls go unlimited", exc_info=True)
        self._redis_down = True
        self._skip_until = time.monotonic() + _REDIS_RETRY_AFTER_SECONDS
