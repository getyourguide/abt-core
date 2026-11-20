"""Run state for the agent invoke API, shared by every replica through Redis.

``abt watch consume --serve-api`` executes a run on one pod and may be polled through another; the record
both of them read lives here, not in any process.

One JSON string per run (not a hash): a poll is a single atomic read with no type coercion, and every
transition is a WATCH/MULTI compare-and-swap anyway. No Lua — not every managed Redis allows scripting,
and ``fakeredis`` (used by the tests) does not implement ``EVAL``; see ``RedisQueue._cas_while_held``.

A worker holds a short **lease** on a run while it executes and keeps renewing it (the heartbeat Temporal and
SQS visibility-timeout extension use for the same job). ``--acks-late`` redelivery can therefore tell a run
that is still alive from one whose worker died, instead of guessing from how long the queue entry sat idle.
"""

from __future__ import annotations

import enum
import hashlib
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol

import orjson

from abt.infra.redaction import redact_sensitive_text
from abt.loom.invoke_protocol import (
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    TERMINAL_STATUSES,
)
from abt.watch.invoke_config import DEFAULT_RUN_TTL_SECONDS

#: Longest result stored per run; the rest is dropped and the run is marked ``output_truncated``. Run records
#: live in Redis memory for the whole TTL, so one runaway output must not be able to exhaust it.
MAX_STORED_OUTPUT_CHARS = 1_000_000
# Disjoint prefixes: a caller-supplied run id in a URL can only ever address ``abt:run:<id>``.
_RUN_KEY_PREFIX = "abt:run:"
_IDEM_KEY_PREFIX = "abt:runidem:"
_LEASE_KEY_PREFIX = "abt:runlease:"
_REPUBLISH_KEY_PREFIX = "abt:runrepub:"
#: Attempts at claiming an idempotency key whose previous holder expired between our SET NX and GET.
_IDEM_CLAIM_ATTEMPTS = 3
#: Tries at a state change that keeps losing the race to another writer of the same record.
_TRANSITION_ATTEMPTS = 5

#: A worker that stops renewing loses its run after this long. Must stay well under ``--reclaim-idle-seconds``
#: so a redelivery after a crash finds the lease already expired.
LEASE_TTL_SECONDS = 60
#: How often a running worker renews its lease.
LEASE_RENEW_SECONDS = 20

#: Longest ``idempotency_key`` the API accepts.
MAX_IDEMPOTENCY_KEY_LENGTH = 256


class IdempotencyConflict(Exception):
    """The idempotency key was already used for a different agent input."""


class Claim(enum.Enum):
    """Result of a worker asking to execute a run."""

    #: This worker now owns the run and must keep its lease renewed.
    ACQUIRED = "acquired"
    #: Another worker is executing it right now; try again later.
    HELD_ELSEWHERE = "held_elsewhere"
    #: Nothing to execute: the run is finished, gone, or not the one the request names.
    FINISHED = "finished"


class RunStore(Protocol):
    """Durable, replica-shared state for invoked agent runs."""

    async def create(
        self,
        agent: str,
        input_text: str,
        idempotency_key: str | None,
        *,
        template_vars: dict[str, str] | None = None,
    ) -> tuple[str, bool]:
        """Register a queued run. Returns ``(run_id, created)``; ``created`` is False when the key already
        maps to a run (that run's id is returned). Raises :class:`IdempotencyConflict` on a payload mismatch."""
        ...

    async def claim(self, run_id: str, owner: str, *, agent: str) -> Claim:
        """Take the run for execution: lease it and move it to ``running`` (from ``queued``, or from ``running``
        when the previous holder's lease has expired — its worker died)."""
        ...

    async def renew_lease(self, run_id: str, owner: str) -> bool:
        """Extend *owner*'s lease. False when it no longer holds it."""
        ...

    async def release_lease(self, run_id: str, owner: str) -> None: ...

    async def lease_held(self, run_id: str) -> bool:
        """Whether some worker is executing the run right now."""
        ...

    async def in_progress(self, run_id: str) -> bool:
        """Whether the run is still wanted: waiting for a worker, or being executed by one.

        False for a run that is finished, expired, or was started and then lost its worker."""
        ...

    async def abandon(self, run_id: str, error: str) -> bool:
        """Mark a run ``failed`` because the queue gave up on it, unless it is still wanted (waiting for a worker or
        being executed) — a run that was started and lost its worker is the only kind that is abandoned.

        False when it is in progress, already final, or gone."""
        ...

    async def cancel(self, run_id: str, *, agent: str) -> tuple[str, bool] | None:
        """Stop a run nobody wants any more. Returns ``(status, changed)``, or ``None`` when the run is unknown or
        belongs to another agent.

        A run no worker is executing (``queued``, or ``running`` with an expired lease) becomes ``cancelled`` at
        once. One a worker holds stays ``running`` with ``cancel_requested`` set, for that worker to stop and
        record (see :meth:`cancel_requested`). A finished run is left as it is. *changed* is whether this call
        moved the record."""
        ...

    async def cancel_requested(self, run_id: str) -> bool:
        """Whether the run was cancelled, or asked to be, so its worker should stop executing it."""
        ...

    async def finish_cancelled(self, run_id: str) -> bool:
        """Record that the worker stopped the run because it was cancelled. False when the run is missing or
        already terminal (a cancel that was applied directly, or a result that landed first)."""
        ...

    async def claim_republish(self, run_id: str, window_seconds: float) -> bool:
        """True for at most one caller per *window_seconds*: whoever may re-publish a stuck run."""
        ...

    async def finish(
        self, run_id: str, *, ok: bool, output: str | None, tokens_in: int, tokens_out: int, error: str | None
    ) -> bool:
        """Record the outcome, once. False when the run is missing or already terminal."""
        ...

    async def get(self, run_id: str) -> dict[str, Any] | None: ...

    async def lookup(
        self,
        agent: str,
        input_text: str,
        idempotency_key: str | None,
        *,
        template_vars: dict[str, str] | None = None,
    ) -> str | None:
        """The id of the run this idempotency key already maps to, without creating one. Raises
        :class:`IdempotencyConflict` when the key was used for a different input or vars."""
        ...

    async def mark_published(self, run_id: str) -> None:
        """Record that the run's request reached the queue."""
        ...

    async def release_republish(self, run_id: str) -> None:
        """Let the next caller republish the run again (the republish that claimed it failed)."""
        ...


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _fingerprint(agent: str, input_text: str, template_vars: dict[str, str] | None) -> str:
    """What an idempotency key is bound to. A run without vars hashes exactly as it did before vars existed, so
    keys already held across a deploy still match their retries."""
    base = _sha256(f"{agent}\0{input_text}")
    if not template_vars:
        return base
    # The vars are appended to the *digest*, not to the text: input may contain NUL, so appending to the text
    # would let an input that ends in a vars-looking suffix collide with a shorter input plus those vars.
    return _sha256(base + "\0" + orjson.dumps(template_vars, option=orjson.OPT_SORT_KEYS).decode())


def is_run_id(value: str) -> bool:
    """Whether *value* is an id :class:`RedisRunStore` could have issued (a canonical lowercase UUIDv4 hex)."""
    try:
        return uuid.UUID(hex=value, version=4).hex == value
    except ValueError:
        return False


def _mark_cancelled(record: dict[str, Any]) -> None:
    record.update(status=STATUS_CANCELLED, ok=False, error=STATUS_CANCELLED)


def _storable(text: str | None) -> str | None:
    """*text* with anything JSON cannot carry replaced: a model can emit a lone surrogate, which makes
    serialization raise, and a result that can never be stored leaves its run stuck ``running`` forever."""
    return None if text is None else text.encode("utf-8", "replace").decode("utf-8")


class RedisRunStore:
    """:class:`RunStore` over a ``redis.asyncio`` client (decode_responses=True)."""

    def __init__(
        self, client: Any, *, ttl_seconds: int = DEFAULT_RUN_TTL_SECONDS, lease_ttl_seconds: int = LEASE_TTL_SECONDS
    ) -> None:
        from abt.watch.queue import _import_redis

        self._client = client
        self._ttl = ttl_seconds
        self._lease_ttl = lease_ttl_seconds
        self._watch_error: type[Exception] = _import_redis()[1].WatchError

    async def create(
        self,
        agent: str,
        input_text: str,
        idempotency_key: str | None,
        *,
        template_vars: dict[str, str] | None = None,
    ) -> tuple[str, bool]:
        fingerprint = _fingerprint(agent, input_text, template_vars)
        # The key is caller-controlled: hash it so it can never shape the Redis key name.
        idem_key = f"{_IDEM_KEY_PREFIX}{agent}:{_sha256(idempotency_key)}" if idempotency_key else None
        for _ in range(_IDEM_CLAIM_ATTEMPTS):
            run_id = uuid.uuid4().hex
            now = time.time()
            record = {
                "run_id": run_id,
                "agent": agent,
                "status": STATUS_QUEUED,
                "output": None,
                "ok": False,
                "tokens_in": 0,
                "tokens_out": 0,
                "error": None,
                "output_truncated": False,
                "cancel_requested": False,
                "published_at": None,  # set once the request has reached the queue; a retry republishes until then
                "created_at": now,
                "updated_at": now,
                "ttl_seconds": self._ttl,
                "idem_ref": idem_key,
            }
            # Record first, idempotency pointer second: the pointer never names a run that cannot be read.
            await self._client.set(f"{_RUN_KEY_PREFIX}{run_id}", orjson.dumps(record).decode(), ex=self._ttl)
            if idem_key is None or await self._client.set(idem_key, f"{run_id}:{fingerprint}", nx=True, ex=self._ttl):
                return run_id, True
            await self._client.delete(f"{_RUN_KEY_PREFIX}{run_id}")
            held = await self._client.get(idem_key)
            if held is None:
                continue  # expired between our SET NX and GET: claim it ourselves
            existing_id, _, existing_fingerprint = str(held).partition(":")
            if existing_fingerprint != fingerprint:
                raise IdempotencyConflict(f"idempotency_key already used with a different input or vars for '{agent}'")
            return existing_id, False
        raise RuntimeError("could not claim idempotency key")

    async def claim(self, run_id: str, owner: str, *, agent: str) -> Claim:
        record = await self.get(run_id)
        # ``agent`` is checked against the record, not trusted from the queue entry: a forged or stale wire
        # must not execute (or finish) a run that belongs to another agent.
        if record is None or record["status"] in TERMINAL_STATUSES or record["agent"] != agent:
            return Claim.FINISHED
        if not await self._client.set(f"{_LEASE_KEY_PREFIX}{run_id}", owner, nx=True, ex=self._lease_ttl):
            return Claim.HELD_ELSEWHERE
        if not await self._transition(
            run_id, {STATUS_QUEUED, STATUS_RUNNING}, lambda r: r.update(status=STATUS_RUNNING)
        ):
            await self.release_lease(run_id, owner)
            return Claim.FINISHED
        return Claim.ACQUIRED

    async def renew_lease(self, run_id: str, owner: str) -> bool:
        key = f"{_LEASE_KEY_PREFIX}{run_id}"
        if await self._cas_while_held(key, owner, lambda pipe: pipe.expire(key, self._lease_ttl)):
            return True
        # A Redis outage longer than the lease lets it lapse while the agent is still running. Take it back
        # if nobody else has, or a redelivery would start a second copy of a run that is alive.
        if await self._client.set(key, owner, nx=True, ex=self._lease_ttl):
            record = await self.get(run_id)
            if record is not None and record["status"] == STATUS_RUNNING:
                return True
            await self.release_lease(run_id, owner)
        return False

    async def lease_held(self, run_id: str) -> bool:
        return bool(await self._client.exists(f"{_LEASE_KEY_PREFIX}{run_id}"))

    async def in_progress(self, run_id: str) -> bool:
        # Never started (``queued``) is waiting its turn, not lost: a backlog deeper than the workers' capacity
        # looks exactly like this. Only a run that was started and then lost its worker is not in progress.
        record = await self.get(run_id)
        if record is None or record["status"] in TERMINAL_STATUSES:
            return False
        return record["status"] == STATUS_QUEUED or await self.lease_held(run_id)

    async def abandon(self, run_id: str, error: str) -> bool:
        if await self.in_progress(run_id):
            return False
        return await self.finish(run_id, ok=False, output=None, tokens_in=0, tokens_out=0, error=error)

    async def cancel(self, run_id: str, *, agent: str) -> tuple[str, bool] | None:
        for _ in range(_TRANSITION_ATTEMPTS):
            record = await self.get(run_id)
            if record is None or record["agent"] != agent:
                return None
            status = record["status"]
            if status in TERMINAL_STATUSES:
                return status, False
            if status == STATUS_RUNNING and await self.lease_held(run_id):
                if record.get("cancel_requested"):
                    return status, False
                moved = await self._transition(run_id, {STATUS_RUNNING}, lambda r: r.update(cancel_requested=True))
                outcome = STATUS_RUNNING
            else:
                # Nobody is executing it, so nobody is left to stop: a request nobody will read would hang forever.
                moved = await self._transition(run_id, {status}, _mark_cancelled)
                outcome = STATUS_CANCELLED
            if moved:
                return outcome, True
            # The record moved under us (a worker claimed it, or finished): decide again from its new state.
        raise RuntimeError(f"could not cancel run {run_id}: its record kept changing")

    async def cancel_requested(self, run_id: str) -> bool:
        record = await self.get(run_id)
        return record is not None and (record["status"] == STATUS_CANCELLED or bool(record.get("cancel_requested")))

    async def finish_cancelled(self, run_id: str) -> bool:
        return await self._transition(run_id, {STATUS_QUEUED, STATUS_RUNNING}, _mark_cancelled)

    async def claim_republish(self, run_id: str, window_seconds: float) -> bool:
        return bool(
            await self._client.set(f"{_REPUBLISH_KEY_PREFIX}{run_id}", "1", nx=True, ex=max(1, int(window_seconds)))
        )

    async def release_lease(self, run_id: str, owner: str) -> None:
        key = f"{_LEASE_KEY_PREFIX}{run_id}"
        await self._cas_while_held(key, owner, lambda pipe: pipe.delete(key))

    async def finish(
        self, run_id: str, *, ok: bool, output: str | None, tokens_in: int, tokens_out: int, error: str | None
    ) -> bool:
        text = _storable(output)
        truncated = text is not None and len(text) > MAX_STORED_OUTPUT_CHARS
        return await self._transition(
            run_id,
            {STATUS_QUEUED, STATUS_RUNNING},
            lambda r: r.update(
                status=STATUS_SUCCEEDED if ok else STATUS_FAILED,
                ok=ok,
                output=text[:MAX_STORED_OUTPUT_CHARS] if truncated else text,
                output_truncated=truncated,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                error=_storable(redact_sensitive_text(error) if error else error),
            ),
        )

    async def get(self, run_id: str) -> dict[str, Any] | None:
        raw = await self._client.get(f"{_RUN_KEY_PREFIX}{run_id}")
        return None if raw is None else orjson.loads(raw)

    async def lookup(
        self,
        agent: str,
        input_text: str,
        idempotency_key: str | None,
        *,
        template_vars: dict[str, str] | None = None,
    ) -> str | None:
        if not idempotency_key:
            return None
        held = await self._client.get(f"{_IDEM_KEY_PREFIX}{agent}:{_sha256(idempotency_key)}")
        if held is None:
            return None
        existing_id, _, existing_fingerprint = str(held).partition(":")
        if existing_fingerprint != _fingerprint(agent, input_text, template_vars):
            raise IdempotencyConflict(f"idempotency_key already used with a different input or vars for '{agent}'")
        return existing_id

    async def mark_published(self, run_id: str) -> None:
        await self._transition(
            run_id, {STATUS_QUEUED, STATUS_RUNNING}, lambda r: r.update(published_at=time.time()), touch=False
        )

    async def release_republish(self, run_id: str) -> None:
        await self._client.delete(f"{_REPUBLISH_KEY_PREFIX}{run_id}")

    async def _transition(
        self,
        run_id: str,
        allowed_from: set[str],
        apply: Callable[[dict[str, Any]], object],
        *,
        touch: bool = True,
    ) -> bool:
        """Apply *apply* to the record iff its status is in *allowed_from* (a compare-and-swap).

        *allowed_from* never holds a terminal status, so a finished run's result is never overwritten. A
        concurrent writer just means the swap is tried again on the fresh record: giving up there would read as
        "already moved on", and a worker would skip a run nobody has executed. *touch* bumps ``updated_at``
        (state changes do; bookkeeping like ``published_at`` does not)."""
        for _ in range(_TRANSITION_ATTEMPTS):
            outcome = await self._transition_once(run_id, allowed_from, apply, touch=touch)
            if outcome is not None:
                return outcome
        return False

    async def _transition_once(
        self, run_id: str, allowed_from: set[str], apply: Callable[[dict[str, Any]], object], *, touch: bool
    ) -> bool | None:
        """One WATCH/MULTI/EXEC attempt: True applied, False refused (missing or wrong status), None lost a race."""
        key = f"{_RUN_KEY_PREFIX}{run_id}"
        async with self._client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            raw = await pipe.get(key)
            if raw is None:
                return False
            record = orjson.loads(raw)
            if record["status"] not in allowed_from:
                return False
            apply(record)
            if touch:
                record["updated_at"] = time.time()
            pipe.multi()
            pipe.set(key, orjson.dumps(record).decode(), ex=record.get("ttl_seconds", self._ttl))
            try:
                await pipe.execute()
            except self._watch_error:
                return None
        return True

    async def _cas_while_held(self, key: str, owner: str, apply: Callable[[Any], object]) -> bool:
        """WATCH/MULTI/EXEC: run ``apply(pipe)`` iff *key* still holds *owner* (same shape as the queue's lease CAS)."""
        async with self._client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            if await pipe.get(key) != owner:
                return False
            pipe.multi()
            apply(pipe)
            try:
                await pipe.execute()
            except self._watch_error:
                return False
        return True
