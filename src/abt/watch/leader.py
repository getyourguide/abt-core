"""Leader election for `abt watch produce` replicas.

Slack Socket Mode load-balances events across sockets sharing one app token —
two triggerer replicas each opening a socket silently drop a random subset of
events, so `replicas: N` needs coordination. This
module makes replicas safe automatically: a Redis-backed lease (``SET NX PX``
+ ``WATCH``/``MULTI``/``EXEC`` renew — see ``watch/queue.py``) elects one
leader; standbys poll until the lease frees up and take over.

Split-brain avoidance: the leader tracks its OWN lease deadline locally, not
just Redis's opinion of it. If Redis becomes unreachable, a successful
``renew_lease()`` never arrives — the leader must not assume it's still safe
to keep running past the point its own lease would have expired anyway.
Stepping down as a false negative during a transient Redis blip is always
safer than two replicas running the same Slack socket concurrently.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from abt.log import get_logger
from abt.watch._health import serve_health

logger = get_logger(__name__)

_TICK_FRACTION = 3  # renew/acquire attempts per lease period


def default_group(*, selectors: list[str] | None, tags: list[str] | None, watch_all: bool) -> str:
    """Derive a stable lease key from the trigger selection.

    Different `abt watch produce` fleets (different -s/--tags scopes) must not
    contend for the same lease — each scope gets its own leader.
    """
    if watch_all:
        return "all"
    parts = sorted(selectors or []) + [f"tag:{t}" for t in sorted(tags or [])]
    return ",".join(parts) or "all"


class LeaderElectedRunner:
    """Wraps a runner factory with a Redis lease: only the elected leader runs it."""

    def __init__(
        self,
        runner_factory: Callable[[], Any],
        queue: Any,
        *,
        group: str,
        holder_id: str,
        lease_seconds: float = 15.0,
        health_port: int | None = None,
    ) -> None:
        self._factory = runner_factory
        self._queue = queue
        self._group = group
        self._holder_id = holder_id
        self._lease_seconds = lease_seconds
        self._health_port = health_port
        self._running = False
        self._stop_event: asyncio.Event | None = None
        self._is_leader = False
        self._lease_deadline: float = 0.0
        self._inner: Any = None
        self._inner_task: asyncio.Task[None] | None = None
        self._health_server: asyncio.Server | None = None
        self._last_error: str | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()

    @property
    def queue(self) -> Any:
        """The queue backing leader election (used by callers to ping/close it)."""
        return self._queue

    async def run(self) -> None:
        """Main loop: alternate acquire/renew attempts until :meth:`stop` is called."""
        self._running = True
        self._stop_event = asyncio.Event()
        logger.info(
            "Triggerer: leader election starting (group=%r, holder=%r, lease=%.0fs)",
            self._group,
            self._holder_id,
            self._lease_seconds,
        )

        if self._health_port is not None:
            self._health_server = await serve_health(self._health_port, self.health_status, name="Triggerer")

        interval = max(1.0, self._lease_seconds / _TICK_FRACTION)
        try:
            while self._running:
                try:
                    await self._tick()
                except Exception:
                    logger.warning("Triggerer: leader-election tick failed", exc_info=True)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                except TimeoutError:
                    pass  # interval elapsed — tick again
        finally:
            await self._step_down()
            # A crash's background release (_schedule_lease_release) may still
            # be in flight — without this, the CLI closes the event loop right
            # after run() returns and the release either never completes or
            # logs a "Task was destroyed but it is pending" warning.
            if self._background_tasks:
                await asyncio.gather(*self._background_tasks, return_exceptions=True)
            if self._health_server is not None:
                self._health_server.close()
                await self._health_server.wait_closed()
            logger.info("Triggerer: stopped")

    async def stop(self) -> None:
        """Signal graceful shutdown: releases leadership if held."""
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()

    async def _tick(self) -> None:
        now = time.monotonic()
        if not self._is_leader:
            try:
                won = await self._queue.acquire_lease(self._group, self._holder_id, self._lease_seconds)
            except Exception:
                logger.debug("Triggerer: lease acquire attempt failed (Redis unreachable?)", exc_info=True)
                return
            if won:
                self._become_leader(now)
            return

        try:
            renewed = await self._queue.renew_lease(self._group, self._holder_id, self._lease_seconds)
        except Exception:
            # Unconfirmed, not denied: Redis is unreachable, so we don't know
            # whether we still hold the lease. Step down only once our OWN
            # lease deadline has actually passed — never before. That is the
            # split-brain guard: we never trust our own belief that we're
            # still leader past the point Redis itself would have honored it.
            logger.warning("Triggerer: lease renew attempt failed (Redis unreachable?)", exc_info=True)
            if now >= self._lease_deadline:
                logger.warning("Triggerer: lease unconfirmed past deadline, stepping down")
                await self._step_down()
            return

        if renewed:
            self._lease_deadline = now + self._lease_seconds
            return

        # Redis explicitly confirms another holder now owns the lease — step
        # down immediately. Waiting out our local deadline here (as in the
        # unconfirmed branch above) would recreate the exact split-brain
        # window this whole mechanism exists to prevent: the new holder is
        # already running while we'd still be running too.
        logger.warning("Triggerer: lease lost to another holder, stepping down")
        await self._step_down()

    def _become_leader(self, now: float) -> None:
        logger.info("Triggerer: acquired leadership (group=%r)", self._group)
        try:
            inner = self._factory()
            inner_task = asyncio.create_task(inner.run())
        except Exception as exc:
            # We already won the lease in Redis at this point — if we don't
            # release it here, we'd be stuck forever renewing a lease for a
            # leader that never actually started anything, locking every peer
            # out of taking over.
            logger.exception("Triggerer: failed to start inner runner after winning the lease, releasing it")
            # Without this, health_status() would report 200 (running, no
            # last_error) even though nothing is actually running — masking a
            # persistent misconfiguration from k8s/supervisors indefinitely.
            self._last_error = type(exc).__name__  # the message stays in the log above; see runner.py
            self._schedule_lease_release()
            return
        self._is_leader = True
        # A prior stint's crash must not permanently latch health_status() into
        # 503 — this is a fresh, successful attempt.
        self._last_error = None
        self._lease_deadline = now + self._lease_seconds
        self._inner = inner
        self._inner_task = inner_task
        self._inner_task.add_done_callback(self._on_inner_done)

    def _on_inner_done(self, task: asyncio.Task[None]) -> None:
        """Watch the inner runner's task in case it crashes without our involvement."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        self._last_error = type(exc).__name__  # the message stays in the log below; see runner.py
        logger.exception("Triggerer: inner watch runner crashed while leader", exc_info=exc)
        self._is_leader = False
        self._inner = None
        self._inner_task = None
        # _step_down() is async and this callback isn't, so release in the
        # background rather than leaving the lease to expire on its own TTL —
        # an unreleased lease here blocks BOTH ourselves and every peer from
        # taking back over until lease_seconds elapses, turning one crash into
        # a full lease-period outage instead of an instant failover.
        self._schedule_lease_release()

    def _schedule_lease_release(self) -> None:
        release_task = asyncio.create_task(self._release_lease_best_effort())
        self._background_tasks.add(release_task)
        release_task.add_done_callback(self._background_tasks.discard)

    async def _release_lease_best_effort(self) -> None:
        try:
            await self._queue.release_lease(self._group, self._holder_id)
        except Exception:
            logger.debug("Triggerer: background lease release failed (harmless)", exc_info=True)

    async def _step_down(self) -> None:
        if self._inner_task is not None:
            inner_task, self._inner_task = self._inner_task, None
            inner, self._inner = self._inner, None
            if inner is not None:
                await inner.stop()
            try:
                await inner_task
            except Exception:
                logger.debug("Triggerer: inner runner raised on shutdown", exc_info=True)
        if self._is_leader:
            self._is_leader = False
            await self._release_lease_best_effort()

    def health_status(self) -> tuple[int, dict[str, Any]]:
        """Standby is a HEALTHY state, not a degraded one — only a crash or explicit stop is unhealthy."""
        healthy = self._running and self._last_error is None
        payload: dict[str, Any] = {
            "healthy": healthy,
            "running": self._running,
            "leader": self._is_leader,
            "group": self._group,
            "holder_id": self._holder_id,
            "last_error": self._last_error,
        }
        if self._is_leader and self._inner is not None and hasattr(self._inner, "health_status"):
            try:
                _, inner_payload = self._inner.health_status()
                payload["inner"] = inner_payload
            except Exception:
                logger.debug("Triggerer: inner health_status() failed", exc_info=True)
        return (200 if healthy else 503, payload)
