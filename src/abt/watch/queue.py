"""Redis Streams queue: the distributed transport between `abt watch produce` and `abt watch consume`.

Single stream, single consumer group, competing consumers — any worker takes
any job, no manual sharding. Design choices (see PR discussion for the full
research trail):

- **NOACK reads by default (at-most-once).** Matches Celery's own default
  (``acks_late=False``): a job lost to a mid-run crash is cheaper than a
  duplicate LLM run or a duplicate Slack post for a non-idempotent workflow.
- **Opt-in ``acks_late=True`` (at-least-once).** Acks only after the workflow
  finishes; a crashed/evicted worker leaves its job in the PEL, where
  ``reclaim_pending()`` (XAUTOCLAIM, run periodically by every live worker —
  the claim itself is atomic, so concurrent sweeps never double-claim one
  entry) hands it to another worker. Entries exceeding ``max_deliveries`` are
  dead-lettered instead of retried forever. This reopens the duplicate-run
  risk NOACK avoids; ``mark_completed``/``is_completed`` narrow (not close)
  that window with a short-TTL marker, same idea as the enqueue-side dedup
  below. Every ``consume`` replica sharing a queue must use the same setting.
- **Dedup at enqueue** (``SET NX PX``), not at consume: duplicates never reach
  the queue, so workers do zero dedup work.
- **MAXLEN-capped stream**: durability across worker downtime/deploys without
  unbounded growth.
- Never spawns its own Redis — see the CLI's fail-fast connectivity check.
  Bring-your-own-broker (Redis ≥7.0 or Valkey) is the deliberate, researched
  choice: no mainstream orchestrator (Airflow, Celery, Temporal, Prefect)
  embeds/spawns its broker for a distributed mode.
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import orjson

from abt.log import get_logger
from abt.watch.dispatcher import steering_thread_key, watch_metric
from abt.watch.models import AGENT_WIRE_KINDS

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Collection

    import redis.asyncio as redis_asyncio

logger = get_logger(__name__)

_STREAM_KEY = "abt:dispatch"
_GROUP = "workers"
_MAXLEN = 10_000
_BLOCK_MS = 3_000
_READ_COUNT = 10
# How often a consumer with no free capacity re-checks it (see ``consume(batch_size=...)``).
_NO_CAPACITY_POLL_SECONDS = 0.1
# NOACK means the PEL should be ~empty in normal operation — this sweep is
# ghost-entry GC (a MAXLEN trim landing on a still-pending ID) and idle
# consumer-name cleanup (k8s pod names churn on every restart), not a
# durability mechanism.
_AUTOCLAIM_MIN_IDLE_MS = 5 * 60 * 1_000
_IDLE_CONSUMER_MS = 60 * 60 * 1_000
# redis-py's own default socket_timeout is tighter than _BLOCK_MS (3s) plus
# realistic TLS/network jitter to a managed Redis (ElastiCache, etc.) — the client
# then raises its own TimeoutError while the server is still legitimately holding
# the blocking read open, indistinguishable in the logs from a real outage. This
# widened value applies only to the dedicated consume connection (see
# ``_consume_client`` below) — everything else (ping, publish, dedup, leases,
# hygiene) stays on redis-py's default so a genuinely dead Redis still fails fast.
_SOCKET_TIMEOUT_SECONDS = _BLOCK_MS / 1000 + 15.0
_LEASE_KEY_PREFIX = "abt:leader:"
_DLQ_STREAM_KEY = f"{_STREAM_KEY}:dlq"
_COMPLETED_KEY_PREFIX = "abt:done:"
_STATUS_REF_PREFIX = "abt:progress:status:"
# A braced thread id is the hash tag, so a thread's two keys share a slot on Redis Cluster.
_STEER_ACTIVE_KEY = "abt:steer:{%s}:active"
_STEER_INBOX_KEY = "abt:steer:{%s}:inbox"
_STEER_PROCESSING_KEY = "abt:steer:{%s}:processing"
# A crashed worker never releases its hold; the set expires instead of blocking the clear forever.
# Kept short on purpose: a stale member makes every later run in that thread restore the status
# instead of clearing it, which is visible, while a run outlasting this only clears early.
# Refreshed by every hold, so it only lapses once a thread has been quiet this long.
_STATUS_REF_TTL_SECONDS = 3600
# An inbox or processing list nobody reads (its worker died and no run followed) is dropped after this long.
_STEER_INBOX_TTL_SECONDS = 3600

#: Consecutive queue read (consumer) or publish (producer) failures after which the health endpoint
#: reports 503. Refused reads retry about once a second, so the default flips a probe after ~5s of a
#: dead queue, while a single dropped connection or failover blip stays green.
MAX_CONSECUTIVE_QUEUE_FAILURES = 5

#: A streak only counts as an outage while its latest failure is this recent. A producer attempts the
#: queue only when an event arrives, so without the age limit it would stay 503 after the queue
#: recovered until the next event. Consumers fail at least every ~20s while the queue is down.
_STREAK_FRESH_SECONDS = 60.0

#: A publish is attempted this many times, sleeping 0.5s then 1s between attempts, so a connection
#: drop or a short failover does not drop the event. A longer outage still does.
_PUBLISH_ATTEMPTS = 3
_PUBLISH_RETRY_DELAY_SECONDS = 0.5

#: The overflow log repeats at most this often while the backlog stays at the cap.
_OVERFLOW_LOG_INTERVAL_SECONDS = 60.0


def validate_acks_late_timings(*, acks_late: bool, reclaim_idle_seconds: float, completed_ttl_seconds: float) -> None:
    """Raise if the dedup marker can expire before a redelivered duplicate would check it.

    Called from :class:`RedisQueue` itself, not just the CLI, so every
    construction path (CLI, SDK builders, a project calling ``RedisQueue``
    directly) gets the check for free, e.g.::

        RedisQueue(url, acks_late=True, reclaim_idle_seconds=300, completed_ttl_seconds=100)
        # -> ValueError: completed_ttl_seconds (100) must be greater than
        #    reclaim_idle_seconds (300) when acks_late=True, or the duplicate-skip
        #    marker can expire before a redelivered job ever checks it.
    """
    if acks_late and reclaim_idle_seconds <= 0:
        # The claim loop sleeps a third of this between refreshes: zero would spin it on Redis.
        raise ValueError(
            f"reclaim_idle_seconds must be greater than 0 when acks_late=True, got {reclaim_idle_seconds}."
        )
    if acks_late and completed_ttl_seconds <= reclaim_idle_seconds:
        raise ValueError(
            f"completed_ttl_seconds ({completed_ttl_seconds}) must be greater than "
            f"reclaim_idle_seconds ({reclaim_idle_seconds}) when acks_late=True, or the "
            "duplicate-skip marker can expire before a redelivered job ever checks it."
        )


class QueueExtraMissingError(ImportError):
    """The ``queue`` extra (redis) is not installed; a distinct type so the CLI can show it without a traceback."""


def _import_redis() -> tuple[Any, Any]:
    try:
        import redis.asyncio as redis
        import redis.exceptions as redis_exceptions
    except ImportError as exc:
        raise QueueExtraMissingError(
            "Distributed watch mode (`abt watch produce` / `abt watch consume`) requires the 'queue' "
            "extra. Install with: uv pip install 'abt-core[queue] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
    return redis, redis_exceptions


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """One entry of the dead-letter stream, as ``RedisQueue.dead_letter`` wrote it."""

    entry_id: str
    wire: dict[str, Any]
    delivery_count: int
    reason: str
    original_id: str


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """Outcome of ``RedisQueue.replay_dead_letters``: the DLQ ids requeued, and the ones left parked with why."""

    replayed: list[str]
    skipped: dict[str, str]


class FailureStreak:
    """Consecutive-failure counter plus the wall-clock time of the last success, for health payloads."""

    def __init__(self) -> None:
        self.consecutive_failures = 0
        self.last_success_at: float | None = None
        self._last_failure_monotonic = 0.0

    def success(self) -> None:
        self.consecutive_failures = 0
        self.last_success_at = time.time()

    def failure(self) -> None:
        self.consecutive_failures += 1
        self._last_failure_monotonic = time.monotonic()

    @property
    def tripped(self) -> bool:
        return (
            self.consecutive_failures >= MAX_CONSECUTIVE_QUEUE_FAILURES
            and time.monotonic() - self._last_failure_monotonic < _STREAK_FRESH_SECONDS
        )


class RedisQueue:
    """Redis Streams-backed queue. See module docstring for the design rationale."""

    def __init__(
        self,
        url: str,
        *,
        consumer_name: str | None = None,
        maxlen: int = _MAXLEN,
        acks_late: bool = False,
        max_deliveries: int = 5,
        reclaim_idle_seconds: float = 300.0,
        completed_ttl_seconds: float = 600.0,
    ) -> None:
        validate_acks_late_timings(
            acks_late=acks_late, reclaim_idle_seconds=reclaim_idle_seconds, completed_ttl_seconds=completed_ttl_seconds
        )
        redis, redis_exceptions = _import_redis()
        self._exceptions = redis_exceptions
        self._client: redis_asyncio.Redis = redis.from_url(url, socket_keepalive=True, decode_responses=True)
        # Separate connection for the one blocking call (XREADGROUP ... BLOCK inside
        # consume()): sharing _client's socket_timeout across both roles forces a choice
        # between a fail-fast control connection and a blocking read that needs to sit
        # past _BLOCK_MS. redis-py's own PubSub code makes the same split (a per-read
        # timeout override) for the same reason; XREADGROUP's public API doesn't expose
        # that per-call override, so a dedicated connection is the available equivalent.
        self._consume_client: redis_asyncio.Redis = redis.from_url(
            url, socket_keepalive=True, decode_responses=True, socket_timeout=_SOCKET_TIMEOUT_SECONDS
        )
        # hostname alone collides when multiple `abt watch consume` processes run on one
        # host without a container boundary (k8s pods and `docker compose --scale`
        # each already get a unique hostname, so this only matters for bare
        # multi-process deployments) — appending the PID makes the default unique
        # in every topology without requiring an operator to ever set --worker-id.
        # NOACK means no consumer needs a *stable* identity across restarts (there's
        # no pending-entries list to reclaim), so a PID that changes every restart
        # costs nothing.
        self._consumer_name = consumer_name or f"{socket.gethostname()}-{os.getpid()}"
        # Operator-tunable durability/cost tradeoff: a bigger cap survives longer
        # worker downtime before trimming undelivered entries, at the cost of more
        # memory on Redis. Only meaningful on the publishing side (abt watch produce).
        self._maxlen = maxlen
        self._acks_late = acks_late
        self._max_deliveries = max_deliveries
        self._reclaim_idle_seconds = reclaim_idle_seconds
        self._completed_ttl_seconds = completed_ttl_seconds
        self._group_ready = False
        self._reads = FailureStreak()
        self._last_overflow_log = -_OVERFLOW_LOG_INTERVAL_SECONDS

    @property
    def read_streak(self) -> FailureStreak:
        """Consecutive ``consume()`` read failures; the health endpoint reads this."""
        return self._reads

    @property
    def client(self) -> redis_asyncio.Redis:
        """The control connection, shared with the run store so both use one pool."""
        return self._client

    @property
    def acks_late(self) -> bool:
        """Whether this queue acks after workflow completion (at-least-once) vs. on read (default)."""
        return self._acks_late

    async def ping(self) -> None:
        """Connectivity + auth check — call at startup so failures are loud, not silent.

        Pings both connections: a broken ``_consume_client`` would otherwise
        stay silent until the first ``consume()`` call, surfacing only as a
        retry-with-backoff warning indistinguishable from the timeout bug
        this module works around.
        """
        await self._client.ping()
        await self._consume_client.ping()

    async def close(self) -> None:
        try:
            await self._client.aclose()
        finally:
            await self._consume_client.aclose()

    async def publish(self, wire: dict[str, Any]) -> str:
        entry_id = await self._client.xadd(
            _STREAM_KEY, {"data": orjson.dumps(wire).decode()}, maxlen=self._maxlen, approximate=True
        )
        await self._warn_if_unread_reaches_cap()
        return str(entry_id)

    async def _warn_if_unread_reaches_cap(self) -> None:
        """Surface the one silent job loss: a MAXLEN trim evicting entries no consumer has read.

        Redis counts trimmed entries as read (``XINFO GROUPS`` ``entries-read`` and ``lag`` both skip them), so
        neither the consumer nor ``lag()`` can see the loss afterwards. Only the publisher can: the stream holds read
        history plus the unread backlog and a trim drops the oldest first, so unread entries go once the backlog
        alone reaches the cap (Redis trims in whole blocks, so the first real eviction can come a little later).

        Checked after the ``XADD`` so publishers racing each other still see the full backlog. Without this
        queue's own group (none yet, or only another application's) the whole stream is unread, since the group
        will start at ``0``.
        """
        try:
            groups = await self._client.xinfo_groups(_STREAM_KEY)
            ours = next((g for g in groups if g.get("name") == _GROUP), None)
            backlog = int(await self._client.xlen(_STREAM_KEY)) if ours is None else ours.get("lag")
        except Exception:
            logger.debug("Queue: overflow check failed", exc_info=True)
            return
        if backlog is None or int(backlog) < self._maxlen:
            return
        watch_metric("queue_overflow", unread=int(backlog), maxlen=self._maxlen)
        now = time.monotonic()
        # Every publish past the cap is a lost job and gets a metric; the log line is for the human.
        if now - self._last_overflow_log >= _OVERFLOW_LOG_INTERVAL_SECONDS:
            self._last_overflow_log = now
            logger.error(
                "Queue: %d unread entries reached the stream cap (%d); the stream trims the oldest unread jobs. "
                "Add consumers or raise --stream-maxlen.",
                int(backlog),
                self._maxlen,
            )

    async def dedup_claim(self, key: str, cooldown_seconds: float) -> str | None:
        """``SET key <token> NX PX cooldown`` — the ownership token if NOT recently seen, else ``None``.

        ``cooldown_seconds <= 0`` disables dedup entirely (every claim succeeds)
        instead of passing ``PX 0``/negative to Redis, which ``SET`` rejects as
        an invalid expire time — ``--cooldown 0`` would otherwise raise on
        every single event and break the triggerer. A tiny positive cooldown
        is floored to 1ms rather than truncating to 0 via ``int()``.
        """
        token = uuid.uuid4().hex
        if cooldown_seconds <= 0:
            return token
        px_ms = max(1, int(cooldown_seconds * 1000))
        ok = await self._client.set(f"abt:dedup:{key}", token, nx=True, px=px_ms)
        return token if ok else None

    async def dedup_release(self, key: str, token: str) -> bool:
        """Compare-and-delete a dedup claim (the claimed event was never published).

        Deletes only while the key still holds *token*: if our claim expired while the publish
        stalled and another publisher claimed the key, its claim must survive.
        """
        redis_key = f"abt:dedup:{key}"
        return await self._cas_while_held(redis_key, token, lambda pipe: pipe.delete(redis_key))

    async def hold_status(self, key: str, member: str) -> None:
        """Register *member* (a message) on a Slack thread status (see ``abt.watch.sources._slack_progress``)."""
        redis_key = f"{_STATUS_REF_PREFIX}{key}"
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.sadd(redis_key, member)
            pipe.expire(redis_key, _STATUS_REF_TTL_SECONDS)
            await pipe.execute()

    async def release_status(self, key: str, member: str) -> int:
        """Remove *member*; return how many other members still hold *key*.

        A set rather than a counter: removing a member that is not there (a redelivered request, or
        one whose hold never registered) is a no-op instead of taking away another message's hold.
        Redis drops an emptied set by itself.
        """
        redis_key = f"{_STATUS_REF_PREFIX}{key}"
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.srem(redis_key, member)
            pipe.scard(redis_key)
            _removed, remaining = await pipe.execute()
        return int(remaining)

    async def steer_claim(self, thread_id: str, holder: str, ttl_seconds: float) -> bool:
        """``SET NX PX`` — True if *holder* now runs *thread_id* and accepts steering messages for it."""
        px_ms = max(1, int(ttl_seconds * 1000))
        return bool(await self._client.set(_STEER_ACTIVE_KEY % thread_id, holder, nx=True, px=px_ms))

    async def steer_renew(self, thread_id: str, holder: str, ttl_seconds: float) -> bool:
        """Keep the claim alive iff *holder* still holds it. A holder that dies stops renewing, and the claim lapses."""
        key = _STEER_ACTIVE_KEY % thread_id
        px_ms = max(1, int(ttl_seconds * 1000))
        return await self._cas_while_held(key, holder, lambda pipe: pipe.pexpire(key, px_ms))

    async def steer_release(self, thread_id: str, holder: str) -> bool:
        """Release the claim iff *holder* holds it and nothing is left in the inbox or on the processing list.

        ``True`` once the claim is gone (released, or not *holder*'s any more); ``False`` when messages remain,
        so the caller keeps serving them: a claim let go while one still waits for its turn would let another
        worker take the thread. Raises on a Redis error: an unreleased claim lapses on its own, but only after
        its TTL, and until then replies go to an inbox nobody reads.
        """
        active = _STEER_ACTIVE_KEY % thread_id
        inbox, processing = _STEER_INBOX_KEY % thread_id, _STEER_PROCESSING_KEY % thread_id
        async with self._client.pipeline(transaction=True) as pipe:
            await pipe.watch(active, inbox, processing)
            if await pipe.get(active) != holder:
                return True
            if await pipe.llen(inbox) or await pipe.llen(processing):
                return False
            pipe.multi()  # type: ignore[no-untyped-call]  # redis-py leaves multi() unannotated
            pipe.delete(active)
            try:
                await pipe.execute()
            except self._exceptions.WatchError:
                return False
        return True

    async def steer_push(self, thread_id: str, wire: dict[str, Any]) -> bool:
        """Put *wire* in the inbox of the worker running *thread_id*; ``False`` when no worker does.

        WATCH on the claim makes this atomic with its release: a release that lands in between fails the EXEC,
        so a message is either in the inbox the releasing worker is about to empty, or the caller publishes it.
        An EXEC that succeeds but whose reply is lost makes the caller publish it too: delivery is at least once.
        """
        active, inbox = _STEER_ACTIVE_KEY % thread_id, _STEER_INBOX_KEY % thread_id
        async with self._client.pipeline(transaction=True) as pipe:
            await pipe.watch(active)
            if not await pipe.exists(active):
                return False
            pipe.multi()  # type: ignore[no-untyped-call]  # redis-py leaves multi() unannotated
            pipe.rpush(inbox, orjson.dumps(wire).decode())
            pipe.expire(inbox, _STEER_INBOX_TTL_SECONDS)
            try:
                await pipe.execute()
            except self._exceptions.WatchError:
                return False
        return True

    async def steer_take(self, thread_id: str) -> list[tuple[str, dict[str, Any]]]:
        """Move the inbox of *thread_id* to its processing list and return ``(raw, wire)`` pairs, oldest first.

        A message stays in the processing list until :meth:`steer_done`, so one taken by a worker that dies
        before its agent read it is found again by the next run on the thread (:meth:`steer_requeue`).
        """
        inbox, processing = _STEER_INBOX_KEY % thread_id, _STEER_PROCESSING_KEY % thread_id
        taken: list[tuple[str, dict[str, Any]]] = []
        try:
            while (raw := await self._client.lmove(inbox, processing, "LEFT", "RIGHT")) is not None:
                try:
                    taken.append((raw, orjson.loads(raw)))
                except Exception:
                    logger.warning("Queue: malformed steering message, dropping", exc_info=True)
                    await self._client.lrem(processing, 1, raw)
        except Exception:
            if not taken:
                raise
            # What was moved is the caller's now: losing it with the error would leave it listed, unowned.
            logger.warning("Queue: steering inbox read failed after %d message(s)", len(taken), exc_info=True)
        if taken:
            await self._client.expire(processing, _STEER_INBOX_TTL_SECONDS)
        return taken

    async def steer_done(self, thread_id: str, raw: str) -> None:
        """The message *raw* from :meth:`steer_take` was read by an agent or ran as a turn: forget it."""
        await self._client.lrem(_STEER_PROCESSING_KEY % thread_id, 1, raw)

    async def steer_requeue(self, thread_id: str) -> int:
        """Put the messages that were taken but never finished back at the front of the inbox, in order.

        Returns how many. A claim that lapsed leaves them, and so does a read that failed after Redis moved
        a message: the caller applies this only to messages it has no live handler for.
        """
        inbox, processing = _STEER_INBOX_KEY % thread_id, _STEER_PROCESSING_KEY % thread_id
        moved = 0
        while await self._client.lmove(processing, inbox, "RIGHT", "LEFT") is not None:
            moved += 1
        if moved:
            # LMOVE leaves a newly created inbox without the expiry the pushes give it.
            await self._client.expire(inbox, _STEER_INBOX_TTL_SECONDS)
        return moved

    @property
    def claim_refresh_seconds(self) -> float:
        """How often a worker should call :meth:`keep_claimed`: well inside ``reclaim_idle_seconds``."""
        return self._reclaim_idle_seconds / 3

    async def keep_claimed(self, entry_ids: Collection[str]) -> None:
        """``acks_late`` only: tell the queue this consumer is still executing *entry_ids*.

        ``XCLAIM ... JUSTID`` resets the entries' idle clock without bumping their delivery count, so a
        run longer than ``reclaim_idle_seconds`` is neither reclaimed by another worker (a duplicate run)
        nor counted toward ``max_deliveries`` (a dead-lettered success). Idle time then only measures how
        long a worker has been silent, which is what a crash looks like.
        """
        if not self._acks_late or not entry_ids:
            return
        ids = list(entry_ids)
        # XCLAIM transfers ownership unconditionally, so an entry another worker reclaimed while this one was
        # stalled must not be taken back. The check and the claim are two round trips; a reclaim landing between
        # them costs one more duplicate run, and the next refresh then sees the other owner and stops. One query
        # per id, as in _delivery_counts: a range over several ids can cut off or skip some of them.
        async with self._client.pipeline(transaction=False) as pipe:
            for entry_id in ids:
                pipe.xpending_range(
                    _STREAM_KEY, _GROUP, min=entry_id, max=entry_id, count=1, consumername=self._consumer_name
                )
            results = await pipe.execute()
        mine = [entry_id for entry_id, rows in zip(ids, results, strict=True) if rows]
        if mine:
            await self._client.xclaim(
                _STREAM_KEY, _GROUP, self._consumer_name, min_idle_time=0, message_ids=mine, justid=True
            )

    async def ack(self, entry_id: str | None) -> None:
        """``XACK`` — a no-op (not an error) if ``entry_id`` is ``None`` or was never pending."""
        if entry_id is None:
            return
        await self._client.xack(_STREAM_KEY, _GROUP, entry_id)

    async def is_completed(self, dedup_key: str) -> bool:
        """``acks_late`` only: has a job with this dedup key already run to completion?

        Lets a redelivered duplicate (crash between workflow success and
        ``ack``) short-circuit instead of re-running — narrows, but does not
        eliminate, the at-least-once duplicate-execution window.
        """
        return bool(await self._client.exists(f"{_COMPLETED_KEY_PREFIX}{dedup_key}"))

    async def mark_completed(self, dedup_key: str) -> None:
        """``acks_late`` only: record a successful run so a later redelivery is skipped, not re-run."""
        px_ms = max(1, int(self._completed_ttl_seconds * 1000))
        await self._client.set(f"{_COMPLETED_KEY_PREFIX}{dedup_key}", "1", px=px_ms)

    async def dead_letter(self, entry_id: str, wire: dict[str, Any], *, delivery_count: int, reason: str) -> None:
        """Move an exhausted entry to ``abt:dispatch:dlq`` and ack the source entry.

        Deliberately acks last: if the ``XADD`` itself fails, the entry stays
        pending so the next reclaim sweep retries the dead-letter instead of
        silently losing the record. The reverse failure (``XADD`` succeeds,
        the trailing ``ack`` doesn't) is accepted as-is: the entry stays
        pending and gets dead-lettered again next sweep, appending a second
        record to the DLQ — a harmless duplicate, not a lost one.
        """
        await self._client.xadd(
            _DLQ_STREAM_KEY,
            {
                "data": orjson.dumps(wire).decode(),
                "delivery_count": str(delivery_count),
                "reason": reason,
                "original_id": entry_id,
            },
            maxlen=self._maxlen,
            approximate=True,
        )
        await self.ack(entry_id)

    async def reclaim_pending(
        self,
        *,
        is_live: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
        is_owned: Callable[[str], bool] | None = None,
        on_dead_letter: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any], int]]:
        """``acks_late`` only: reassign PEL entries idle past ``reclaim_idle_seconds`` to this consumer.

        Yields ``(entry_id, wire, delivery_count)`` for entries still under
        ``max_deliveries``; entries beyond that are dead-lettered here instead
        of yielded. A no-op generator when ``acks_late`` is off.

        One bounded ``XAUTOCLAIM`` batch per call, not a scan-to-completion
        loop: this runs every hygiene tick, so a backlog larger than one
        batch simply finishes over a few ticks instead of needing cursor
        bookkeeping here.

        ``XAUTOCLAIM`` is atomic per entry, so any number of live workers can
        run this concurrently with no double-claim race — no leader election
        needed here (unlike the trigger-plane sources, which duplicate-fire
        with no natural arbitration).

        *is_live* is asked about an entry that is over ``max_deliveries``: when its wire says another worker
        is still executing it (a long run, not a poison entry), it is left pending instead of dead-lettered.
        *is_owned* says whether this consumer is executing an entry itself; such an entry is never
        dead-lettered however often it was reclaimed.
        *on_dead_letter* is told the wire of every entry that is dead-lettered, so its owner can fail the work.
        """
        if not self._acks_late:
            return
        await self._ensure_group()
        min_idle_ms = max(1, int(self._reclaim_idle_seconds * 1000))
        try:
            _cursor, claimed, _deleted = await self._client.xautoclaim(
                _STREAM_KEY, _GROUP, self._consumer_name, min_idle_time=min_idle_ms, start_id="0-0", count=50
            )
        except Exception:
            logger.warning("Queue: reclaim autoclaim failed, will retry next sweep", exc_info=True)
            return
        if not claimed:
            return
        delivery_counts = await self._delivery_counts([entry_id for entry_id, _fields in claimed])
        for entry_id, fields in claimed:
            delivery_count = delivery_counts.get(entry_id, 1)
            try:
                wire = orjson.loads(fields["data"])
            except Exception:
                logger.warning("Queue: malformed reclaimed entry, dead-lettering", exc_info=True)
                await self._quarantine_malformed(entry_id, fields)
                continue
            if delivery_count > self._max_deliveries:
                logger.warning(
                    "Queue: entry %s exceeded max_deliveries (%d), dead-lettering", entry_id, self._max_deliveries
                )
                if (is_owned is not None and is_owned(entry_id)) or (is_live is not None and await is_live(wire)):
                    continue
                await self.dead_letter(entry_id, wire, delivery_count=delivery_count, reason="max_deliveries_exceeded")
                if on_dead_letter is not None:
                    await on_dead_letter(wire)
                continue
            yield entry_id, wire, delivery_count

    async def _quarantine_malformed(self, entry_id: str, fields: dict[str, str]) -> None:
        """``acks_late`` only: dead-letter an entry whose ``data`` field won't parse.

        Otherwise it stays pending forever and ``reclaim_pending()`` keeps
        redelivering the same unparseable bytes on every sweep.
        """
        if self._acks_late:
            await self.dead_letter(entry_id, {"unparsed": fields}, delivery_count=0, reason="malformed")

    async def _delivery_counts(self, entry_ids: list[str]) -> dict[str, int]:
        """``XPENDING`` per id, workflowd in one round trip. Fails open (empty dict) — a
        lookup failure must not prematurely dead-letter an entry that hasn't really hit
        the cap.

        One query per id rather than a single ``min=first, max=last`` range: a range can
        skip claimed ids that fall outside a young/old cluster within that span, silently
        defaulting their count back to 1 and letting them dodge ``max_deliveries`` forever.
        """
        if not entry_ids:
            return {}
        try:
            async with self._client.pipeline(transaction=False) as pipe:
                for entry_id in entry_ids:
                    pipe.xpending_range(_STREAM_KEY, _GROUP, min=entry_id, max=entry_id, count=1)
                results = await pipe.execute()
            return {
                entry_id: int(rows[0]["times_delivered"])
                for entry_id, rows in zip(entry_ids, results, strict=True)
                if rows
            }
        except Exception:
            logger.debug("Queue: xpending_range lookup failed, treating as first delivery", exc_info=True)
            return {}

    async def acquire_lease(self, group: str, holder_id: str, lease_seconds: float) -> bool:
        """``SET NX PX`` — True if ``holder_id`` just became the leader for ``group``."""
        px_ms = max(1, int(lease_seconds * 1000))
        ok = await self._client.set(f"{_LEASE_KEY_PREFIX}{group}", holder_id, nx=True, px=px_ms)
        return bool(ok)

    async def _cas_while_held(self, key: str, holder_id: str, apply: Callable[[Any], None]) -> bool:
        """WATCH/MULTI/EXEC: run ``apply(pipe)`` iff ``key`` still equals ``holder_id``.

        Shared compare-and-swap core for ``renew_lease``/``release_lease``/``dedup_release``.
        Atomic CAS rather than a server-side Lua script (EVAL): not every
        managed Redis allows scripting, and ``fakeredis`` — used for this
        module's own tests — doesn't implement EVAL at all. Plain
        ``SET ... XX`` doesn't work here: XX only checks the key *exists*,
        not that its value is ours, so it would happily let holder B "renew"
        or clear a lease actually owned by holder A.

        Returns False (not raise) if ``holder_id`` didn't hold the key, or if
        another holder raced in between our GET and EXEC (WatchError) —
        callers other than a raised connection error always get a boolean.
        """
        async with self._client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            current = await pipe.get(key)
            if current != holder_id:
                return False
            pipe.multi()  # type: ignore[no-untyped-call]
            apply(pipe)
            try:
                result = await pipe.execute()
            except self._exceptions.WatchError:
                return False
        return bool(result and result[0])

    async def renew_lease(self, group: str, holder_id: str, lease_seconds: float) -> bool:
        """Extend the lease iff ``holder_id`` still holds it; False otherwise."""
        key = f"{_LEASE_KEY_PREFIX}{group}"
        px_ms = max(1, int(lease_seconds * 1000))
        return await self._cas_while_held(key, holder_id, lambda pipe: pipe.pexpire(key, px_ms))

    async def release_lease(self, group: str, holder_id: str) -> None:
        """Best-effort release iff ``holder_id`` still holds the lease.

        Never raises — a failed release just means the lease expires on its
        own PX deadline instead of being cleared early; harmless either way.
        """
        key = f"{_LEASE_KEY_PREFIX}{group}"
        try:
            await self._cas_while_held(key, holder_id, lambda pipe: pipe.delete(key))
        except Exception:
            logger.debug("Queue: lease release failed (harmless — it expires on its own)", exc_info=True)

    async def _ensure_group(self) -> None:
        if self._group_ready:
            return
        try:
            # id="0" (not "$"): a first-ever group creation on an already-populated
            # stream should deliver the backlog, not skip it — that backlog IS the
            # durability story (triggerer kept publishing while no worker existed).
            await self._client.xgroup_create(_STREAM_KEY, _GROUP, id="0", mkstream=True)
        except self._exceptions.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._group_ready = True

    async def consume(
        self, stop_flag: Any, *, batch_size: Callable[[], int] | None = None
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Yield ``(entry_id, wire)`` pairs until ``stop_flag.is_set()``.

        *batch_size*, when given, returns how many entries the caller can start right now. Only that many (at
        most ``_READ_COUNT``) are claimed per read, and nothing is claimed while it returns 0. Without it a
        busy worker claims a full batch it cannot start: those entries sit idle in its pending list, get
        reclaimed by other workers and burn their delivery budget while merely waiting their turn.

        ``entry_id`` is only meaningful for acking under ``acks_late=True``;
        callers running with the default (NOACK) can ignore it — acking an id
        Redis never added to a PEL is a harmless no-op.

        Short ``BLOCK`` in a loop that re-checks the stop flag, rather than
        ``BLOCK 0`` + task cancellation — redis-py has a history of leaving a
        connection in a corrupted state when a blocking call is cancelled
        mid-response (fixed in 4.5.3+ by tearing the connection down on
        cancel); a bounded block avoids relying on that path at all.

        ``_ensure_group()`` runs *inside* the loop's own try/except (not once
        before it) so a transient failure right at startup — e.g. Redis blips
        between the CLI's connectivity ping and the first read — retries with
        backoff like every other read error, instead of raising out of this
        generator entirely.
        """
        while not stop_flag.is_set():
            count = _READ_COUNT if batch_size is None else min(_READ_COUNT, batch_size())
            if count <= 0:
                await asyncio.sleep(_NO_CAPACITY_POLL_SECONDS)
                continue
            try:
                await self._ensure_group()
                resp = await self._consume_client.xreadgroup(
                    _GROUP,
                    self._consumer_name,
                    {_STREAM_KEY: ">"},
                    count=count,
                    block=_BLOCK_MS,
                    noack=not self._acks_late,
                )
            except self._exceptions.ResponseError as exc:
                self._record_read_failure()
                if "NOGROUP" in str(exc):
                    # Reset the cached flag; the next loop iteration's own
                    # _ensure_group() call recreates it before reading again.
                    logger.warning("Queue: consumer group missing (stream recreated?), recreating")
                    self._group_ready = False
                else:
                    logger.warning("Queue: consume error, retrying", exc_info=True)
                await asyncio.sleep(1.0)
                continue
            except Exception:
                self._record_read_failure()
                logger.warning("Queue: consume error, retrying", exc_info=True)
                await asyncio.sleep(1.0)
                continue
            self._reads.success()
            if not resp:
                # An empty response *should* only happen after a real BLOCK timeout
                # elapsed, but nothing guarantees that of every client/proxy/mock in
                # every situation — a short sleep is a cheap guard against turning a
                # broken "block" into a tight CPU-bound loop that starves the event
                # loop of everything else (including the stop_flag check itself).
                await asyncio.sleep(0.05)
                continue
            # redis-py's stub types XREADGROUP's return as a broad union (it also
            # covers the RESP2 "OK"/error-string shapes); a truthy `resp` here is
            # always the real [(stream, [(id, fields), ...]), ...] list.
            for _stream_name, entries in cast("list[tuple[str, list[tuple[str, dict[str, str]]]]]", resp):
                for entry_id, fields in entries:
                    try:
                        yield entry_id, orjson.loads(fields["data"])
                    except Exception:
                        logger.warning("Queue: malformed stream entry, dead-lettering", exc_info=True)
                        await self._quarantine_malformed(entry_id, fields)

    def _record_read_failure(self) -> None:
        self._reads.failure()
        watch_metric("queue_read_failed", consecutive=self._reads.consecutive_failures)

    async def hygiene_sweep(self) -> None:
        """Periodic housekeeping: ghost-entry GC + idle consumer-name cleanup.

        The ghost-entry GC autoclaim only runs when ``acks_late`` is off:
        under ``acks_late=True``, ``reclaim_pending()`` already sweeps the
        same PEL with a purpose-built idle threshold and dead-letters
        exhausted entries — running both would be redundant.
        """
        await self._ensure_group()
        if not self._acks_late:
            try:
                cursor = "0-0"
                while True:
                    cursor, _claimed, deleted = await self._client.xautoclaim(
                        _STREAM_KEY,
                        _GROUP,
                        self._consumer_name,
                        min_idle_time=_AUTOCLAIM_MIN_IDLE_MS,
                        start_id=cursor,
                        count=100,
                    )
                    if deleted:
                        logger.warning(
                            "Queue: %d ghost pending entries garbage-collected (trimmed before ack)", len(deleted)
                        )
                    if cursor in ("0-0", 0):
                        break
            except Exception:
                logger.debug("Queue: xautoclaim sweep failed", exc_info=True)
        try:
            consumers = await self._client.xinfo_consumers(_STREAM_KEY, _GROUP)
            for c in consumers:
                name = c.get("name")
                if not name or name == self._consumer_name:
                    continue
                if c.get("pending", 0) == 0 and c.get("idle", 0) > _IDLE_CONSUMER_MS:
                    await self._client.xgroup_delconsumer(_STREAM_KEY, _GROUP, name)
                    logger.info("Queue: removed idle consumer '%s'", name)
        except Exception:
            logger.debug("Queue: consumer hygiene sweep failed", exc_info=True)

    async def dead_letters(self, *, limit: int | None = None) -> list[DeadLetter]:
        """Dead-lettered jobs, oldest first. An entry whose payload is not JSON is listed with an empty wire."""
        rows = await self._client.xrange(_DLQ_STREAM_KEY, count=limit)
        letters = []
        for entry_id, fields in rows:
            try:
                wire = orjson.loads(fields["data"])
            except Exception:
                wire = {}
            letters.append(
                DeadLetter(
                    entry_id=str(entry_id),
                    wire=wire if isinstance(wire, dict) else {},
                    delivery_count=int(fields.get("delivery_count") or 0),
                    reason=str(fields.get("reason", "")),
                    original_id=str(fields.get("original_id", "")),
                )
            )
        return letters

    async def replay_dead_letters(
        self, *, entry_ids: list[str] | None = None, limit: int | None = None
    ) -> ReplayResult:
        """Publish dead-lettered jobs back to the dispatch stream, then drop them from the DLQ.

        The new stream entry has a fresh delivery count, so a replayed job gets the full ``max_deliveries``
        budget again. Publish comes before the delete: a crash in between leaves a duplicate to run, never a
        lost job (the same trade as ``dead_letter``). Two operators replaying the same entry at once can
        therefore both requeue it.

        A malformed entry is not replayed either: ``_quarantine_malformed`` stores the unparsed fields under
        ``unparsed``, so a worker would reject it, and the delete would drop the only copy of those bytes.

        An invoke-API run is not replayed: the worker marked its run ``failed`` when it dead-lettered it, and a
        worker skips a request whose run is finished, so requeuing it would do nothing. The caller resubmits it.
        """
        wanted = set(entry_ids) if entry_ids is not None else None
        replayed: list[str] = []
        skipped: dict[str, str] = {}
        for letter in await self.dead_letters(limit=limit if wanted is None else None):
            if wanted is not None and letter.entry_id not in wanted:
                continue
            if not letter.wire or letter.reason == "malformed":
                skipped[letter.entry_id] = "malformed payload: inspect it with redis-cli, it is not a dispatch request"
            elif letter.wire.get("kind") in AGENT_WIRE_KINDS:
                skipped[letter.entry_id] = "invoke-API run: its run is already marked failed, resubmit it to the API"
            else:
                await self.publish(letter.wire)
                await self._client.xdel(_DLQ_STREAM_KEY, letter.entry_id)
                replayed.append(letter.entry_id)
        for missing in (wanted or set()) - set(replayed) - set(skipped):
            skipped[missing] = "not in the dead-letter stream"
        return ReplayResult(replayed=replayed, skipped=skipped)

    async def dlq_depth(self) -> int | None:
        """Entries parked in the dead-letter stream, or ``None`` when the lookup fails."""
        try:
            return int(await self._client.xlen(_DLQ_STREAM_KEY))
        except Exception:
            logger.debug("Queue: dlq length fetch failed", exc_info=True)
            return None

    async def lag(self) -> int | None:
        """Entries the group has not read yet: the backlog an autoscaler should act on.

        Not XLEN: entries are not removed on read and the stream is only MAXLEN-trimmed,
        so its length is history. ``None`` when Redis cannot say (before 7.0, or once a
        trim has passed the group's position) or the lookup fails.
        """
        try:
            groups = await self._client.xinfo_groups(_STREAM_KEY)
        except Exception:
            logger.debug("Queue: xinfo_groups fetch failed", exc_info=True)
            return None
        lag = next((g for g in groups if g.get("name") == _GROUP), {}).get("lag")
        return int(lag) if lag is not None else None


class RedisDeduper:
    """Deduper backend for distributed mode — a shared cooldown across triggerer replicas."""

    def __init__(self, queue: RedisQueue, *, cooldown_seconds: float) -> None:
        self._queue = queue
        self._cooldown = cooldown_seconds

    async def claim(self, key: str) -> str | None:
        try:
            return await self._queue.dedup_claim(key, self._cooldown)
        except Exception:
            # Fail open: an occasional duplicate dispatch is far cheaper than
            # silently dropping every event because Redis hiccuped.
            logger.warning("Queue: dedup claim failed, allowing event through (key=%s)", key, exc_info=True)
            # workflow_name/source_type only (mirrors dedup_skipped's metric fields in
            # runner.py) — the full key also carries scope_id/thread_id/event_id, too
            # high-cardinality for a metric tag/facet. The raw key stays on the WARNING
            # log above for correlation.
            workflow_name, _, rest = key.partition(":")
            source_type = rest.partition(":")[0]
            watch_metric("dedup_claim_failed_open", workflow=workflow_name, source_type=source_type)
            return uuid.uuid4().hex  # owns nothing in Redis, so its release is a no-op

    async def release(self, key: str, token: str) -> None:
        try:
            await self._queue.dedup_release(key, token)
        except Exception:
            # Worst case the key expires after the cooldown, same as before release existed.
            logger.warning("Queue: dedup release failed (key=%s)", key, exc_info=True)


class QueuePublisherSink:
    """Sink for `abt watch produce`: publish instead of executing."""

    def __init__(self, queue: RedisQueue) -> None:
        self._queue = queue
        self._published = 0
        self._steered = 0
        self._publish_failed = 0
        self._streak = FailureStreak()

    @property
    def streak(self) -> FailureStreak:
        return self._streak

    @property
    def queue(self) -> RedisQueue:
        return self._queue

    async def submit(self, request: Any) -> None:
        """Publish *request*, retrying briefly; re-raises once exhausted so the caller can release its dedup claim.

        A chat message for a thread a worker is running goes to that worker's inbox instead: the stream is read
        only by workers with a free slot, and the message is for the run already in flight.

        A retry after a lost XADD response can enqueue the event twice; that is a rare duplicate run,
        preferred over losing the user's message.
        """
        wire = request.to_wire()
        if await self._steer_remote(request, wire):
            return
        for attempt in range(_PUBLISH_ATTEMPTS):
            try:
                await self._queue.publish(wire)
            except Exception:
                if attempt == _PUBLISH_ATTEMPTS - 1:
                    self._publish_failed += 1
                    self._streak.failure()
                    raise
                logger.warning("Queue: publish failed, retrying (attempt %d)", attempt + 1, exc_info=True)
                await asyncio.sleep(_PUBLISH_RETRY_DELAY_SECONDS * 2**attempt)
            else:
                break
        self._published += 1
        self._streak.success()

    async def _steer_remote(self, request: Any, wire: dict[str, Any]) -> bool:
        thread_id = steering_thread_key(request)
        if thread_id is None:
            return False
        try:
            steered = await self._queue.steer_push(thread_id, wire)
        except Exception:
            logger.warning("Queue: steering push failed, publishing the message instead", exc_info=True)
            return False
        if steered:
            self._steered += 1
            self._streak.success()
            logger.info("Queue: handed '%s' to the worker running thread %s", request.selector, thread_id)
        return steered

    def stats(self) -> dict[str, Any]:
        return {
            "steered": self._steered,
            "published": self._published,
            "publish_failed": self._publish_failed,
            "consecutive_publish_failures": self._streak.consecutive_failures,
            "last_successful_publish_at": self._streak.last_success_at,
        }

    async def drain(self) -> None:
        """No in-flight state to wait for — publish() completes synchronously per call."""
