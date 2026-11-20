"""LocalExecutor — single choke point for in-process agent dispatch.

Split from the trigger plane by design: everything here consumes a
:class:`~abt.watch.models.DispatchRequest` (selector + resolved vars + a
dedup key already claimed) and knows nothing about sources, trigger
credentials, or the compiled manifest. Standalone ``abt watch run`` and
``abt watch consume`` both use this; ``abt watch produce`` uses a queue-publishing sink
instead (see ``watch/queue.py``) — the interface (:class:`Sink`) is shared so
``WatchRunner`` doesn't care which one it's talking to.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import orjson

from abt.contracts.steering import SteeringMessage, steer
from abt.log import get_logger
from abt.watch.models import KIND_AGENT, DispatchRequest, event_thread_key

if TYPE_CHECKING:
    from abt.watch.runner import ProfileSelection

logger = get_logger(__name__)
_metric_logger = get_logger("abt.watch.metrics")

_RETRY_BASE_DELAY_SECONDS = 1.0

#: Events that are a person writing to the conversation, as opposed to a state change (Jira), a reaction
#: or a cron tick: only these are shown to a run already in flight on the thread.
_STEERING_EVENTS = frozenset({("slack", "message"), ("slack", "thread_reply"), ("slack", "app_mention")})


def steering_thread_key(request: DispatchRequest) -> str | None:
    """The thread whose running agent should read *request*'s message, or ``None`` when it is a turn of its own.

    A message with attachments is a turn: only its text could be shown to a running agent.
    """
    if request.kind == KIND_AGENT:
        return None
    event = request.event
    if not str(event.get("text") or "").strip():
        return None
    if (event.get("source_type"), event.get("event_type")) not in _STEERING_EVENTS:
        return None
    if (event.get("raw") or {}).get("files"):
        return None
    return event_thread_key(event)


def watch_metric(event: str, **fields: object) -> None:
    """Emit a ``[WATCH_METRIC] {json}`` line for Datadog log-based metrics.

    Mirrors the ``[TOOL_METRIC]`` convention (no statsd dep; structlog merges the
    bound context in). Never raises — a metrics emit must not kill a dispatch or
    the reconcile loop, so failures degrade to a debug line.
    """
    try:
        line = orjson.dumps({"event": event, **fields}, option=orjson.OPT_SORT_KEYS).decode()
        _metric_logger.info("[WATCH_METRIC] %s", line)
    except Exception:
        _metric_logger.debug("watch_metric emit failed for event=%s", event, exc_info=True)


class RunDeferred(Exception):
    """An invoke request that another worker is executing right now: leave its queue entry pending.

    Not a failure and not a completion — no ack and no completed-marker, so the entry is reclaimed later and
    either finds the run finished or takes it over if that worker died.
    """


class Deduper(Protocol):
    """Suppresses duplicate events by dedup key within a cooldown window.

    Lives on the trigger plane (checked before a request is built/submitted),
    so a duplicate never reaches the execution plane at all — a worker never
    needs to know a cooldown even exists.
    """

    async def claim(self, key: str) -> str | None:
        """Claim ``key``: an ownership token if it was NOT recently claimed, ``None`` for a duplicate."""
        ...

    async def release(self, key: str, token: str) -> None:
        """Forget *our* claim (``token``) whose request never reached the sink, so a redelivery isn't
        suppressed. A no-op when the key has since expired and been claimed by someone else."""
        ...


class InMemoryDeduper:
    """Default dedup backend: an in-process dict with a cooldown window.

    Correct for standalone (single process, single source of truth) and for
    ``abt watch produce`` in a single-replica deployment; a multi-replica
    triggerer needs a shared backend (``RedisDeduper``, ``watch/queue.py``).
    """

    def __init__(self, cooldown_seconds: float) -> None:
        self._cooldown = cooldown_seconds
        #: key -> (claimed at, ownership token)
        self._recent: dict[str, tuple[float, str]] = {}

    async def claim(self, key: str) -> str | None:
        token = uuid.uuid4().hex
        if self._cooldown <= 0:
            return token  # dedup off — matches RedisDeduper's cooldown<=0 behavior
        now = time.time()
        held = self._recent.get(key)
        if held is not None and (now - held[0]) < self._cooldown:
            return None
        self._recent[key] = (now, token)
        self._cleanup(now)
        return token

    async def release(self, key: str, token: str) -> None:
        held = self._recent.get(key)
        if held is not None and held[1] == token:
            del self._recent[key]

    def _cleanup(self, now: float) -> None:
        """Remove expired cooldown entries to prevent unbounded growth."""
        expired = [k for k, (t, _token) in self._recent.items() if (now - t) > self._cooldown * 3]
        for k in expired:
            del self._recent[k]


class Sink(Protocol):
    """Where a normalized :class:`DispatchRequest` goes: run it, or queue it."""

    async def submit(self, request: DispatchRequest) -> None: ...
    def stats(self) -> dict[str, Any]: ...
    async def drain(self) -> None: ...


class LocalExecutor:
    """Executes ``DispatchRequest``s in-process with bounded concurrency."""

    def __init__(
        self,
        project_root: Path,
        *,
        max_concurrent: int = 5,
        retry_attempts: int = 3,
        queue: Any = None,
        on_dispatch_complete: Callable[[], Awaitable[None] | None] | None = None,
        profile: ProfileSelection | None = None,
        invoke_runner: Callable[[DispatchRequest], Awaitable[None]] | None = None,
    ) -> None:
        from abt.watch.runner import ProfileSelection

        if retry_attempts < 1:
            raise ValueError("retry_attempts must be >= 1")
        self._project_root = project_root
        #: The caller's ``--target``/``--profiles-dir``: every dispatch runs against it.
        self._profile = profile or ProfileSelection()
        self._max_concurrent = max_concurrent
        self._in_use = 0  # slots taken: from acquiring the semaphore until the dispatch task finishes
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._active_tasks: set[asyncio.Task[Any]] = set()
        # acks_late only: entry_ids currently dispatching on *this* worker, so the
        # reclaim sweep can skip an entry it would otherwise redeliver to itself —
        # XAUTOCLAIM only knows an entry has been idle too long, not whether this
        # process is still legitimately running it.
        self._active_entry_ids: set[str] = set()
        # Serializes dispatches that share a checkpoint thread_id, so two events
        # on the same conversation (e.g. Jira intentionally dispatching both a
        # status-changed and an assignee-changed event for one issue in the same
        # poll, both keyed to that issue) never write the same persistent
        # checkpoint concurrently. Before --thread-id existed every run was
        # forced --ephemeral, so this race was structurally impossible.
        # ponytail: never evicted, so this grows for the process lifetime — one
        # entry per distinct thread_id ever seen. Fine at watch-loop scale
        # (bounded by live conversation count); add eviction if that stops holding.
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._retry_attempts = retry_attempts
        # Only set by WorkerRunner, and only used when queue.acks_late — every other
        # caller (standalone `abt watch run`, tests) passes None, which skips the
        # ack/completed-marker sequence in _dispatch entirely (no Redis round-trips).
        self._queue = queue
        # Called (with no arguments) once a dispatch finishes, success or failure.
        # Deliberately id-less: AbtRunner.ainvoke() mints its own invocation run_id
        # (core.py) that shadows this dispatcher's run_id_context_scope, so the
        # directory this dispatch actually wrote to is *not* reconstructible from
        # the run_id in scope here — reclaim has to sweep, not probe a path. Only
        # WorkerRunner sets this, and only when repo-cache reclaim is enabled; every
        # other caller (standalone `abt watch run`, tests) leaves it None and this
        # whole path is a single `is not None` check.
        self._on_dispatch_complete = on_dispatch_complete
        # Runs ``kind: agent`` requests (the invoke API); only WorkerRunner sets it. It reports its own
        # failures to the run store rather than raising, so they are acked instead of retried.
        self._invoke_runner = invoke_runner
        self._dispatched = 0
        self._ok = 0
        self._failed = 0

    @property
    def available_slots(self) -> int:
        """How many more dispatches could start right now without waiting for one to finish."""
        return max(0, self._max_concurrent - self._in_use)

    def is_in_flight(self, entry_id: str | None) -> bool:
        """``acks_late`` only: is this entry already dispatching on this worker?"""
        return entry_id is not None and entry_id in self._active_entry_ids

    def in_flight_entry_ids(self) -> frozenset[str]:
        """``acks_late`` only: the queue entries this worker is dispatching right now."""
        return frozenset(self._active_entry_ids)

    def _thread_lock(self, thread_id: str) -> asyncio.Lock:
        """Lock guarding concurrent dispatches that share a checkpoint thread_id.

        ``dict.setdefault`` is the whole implementation: no ``await`` happens
        between the lookup and the insert, so nothing can interleave on this
        single-threaded event loop and race the creation itself.
        """
        return self._thread_locks.setdefault(thread_id, asyncio.Lock())

    def stats(self) -> dict[str, Any]:
        """Lifetime dispatch counters + current in-flight count (for heartbeat/status)."""
        return {
            "dispatched": self._dispatched,
            "ok": self._ok,
            "failed": self._failed,
            "in_flight": len(self._active_tasks),
        }

    async def submit(self, request: DispatchRequest) -> None:
        """Execute a request under the concurrency semaphore.

        Deliberately blocking, not fire-and-forget: the semaphore slot is
        acquired *here*, before the dispatch task is even created, so this
        call stalls once ``max_concurrent`` dispatches are already running.
        Standalone/triggerer-adjacent callers barely notice (one Slack/GitHub
        event at a time). It matters in worker mode: draining a Redis
        backlog reads messages far faster than they can be dispatched, and
        the old fire-and-forget shape created one full asyncio.Task (with
        its own coroutine frame + structlog context) per already-read
        message with no cap — memory grows with backlog size instead of
        with ``max_concurrent``. Blocking here instead lets the queue, which
        already retains the backlog durably, do the buffering.
        """
        entry_id = request.entry_id
        # Before the slot wait: a message for a thread that is already running needs no slot of its own,
        # and queued behind the full slots it would reach the agent only after the agent had finished.
        settled = self._steer_running(request)
        steered = settled is not None
        # Marked in-flight before the semaphore wait (not after), so a reclaim
        # sweep that races a backlog of queued-but-not-yet-running submits also
        # sees this entry as owned by this worker, not just once it starts running.
        if entry_id is not None:
            self._active_entry_ids.add(entry_id)
        try:
            if not steered:
                await self._semaphore.acquire()
                self._in_use += 1
            try:
                task = asyncio.create_task(self._dispatch(request, settled=settled))
            except Exception:
                if not steered:
                    self._in_use -= 1
                    self._semaphore.release()
                raise
        except Exception:
            if entry_id is not None:
                self._active_entry_ids.discard(entry_id)
            raise
        self._active_tasks.add(task)
        task.add_done_callback(partial(self._release_slot, entry_id=entry_id, holds_slot=not steered))

    def _release_slot(self, task: asyncio.Task[Any], *, entry_id: str | None = None, holds_slot: bool = True) -> None:
        self._active_tasks.discard(task)
        if holds_slot:
            self._in_use -= 1
            self._semaphore.release()
        if entry_id is not None:
            self._active_entry_ids.discard(entry_id)

    async def _dispatch(self, request: DispatchRequest, *, settled: asyncio.Future[bool] | None = None) -> None:
        """Execute workflow dispatch. Caller (submit()) already holds the semaphore slot.

        A request handed to the run in flight (*settled* is its outcome) waits until that run has read it. One
        the run ended without reading is dispatched here as a turn, so its ack, retry and progress indicator
        follow the turn like any dispatch's.
        """
        import structlog

        from abt.infra.run_identity import format_run_id, run_id_context_scope

        event = request.event
        # Generate the correlation id here, at the watch boundary, so the
        # "dispatching"/"completed" bracketing lines carry it and it bridges
        # into the run layer: _cmd_dispatch reuses an already-bound run id.
        run_id = format_run_id(kind="dispatch", subject=request.selector)
        # Bind a richer context so concurrent runs are greppable by any
        # dimension (trigger, scope, event type), not just run_id. Every
        # log + [WATCH_METRIC] line below inherits these via merge_contextvars.
        with (
            run_id_context_scope(run_id),
            structlog.contextvars.bound_contextvars(
                workflow=request.selector,
                source_type=event.get("source_type"),
                event_type=event.get("event_type"),
                scope_id=event.get("scope_id"),
                thread_id=event.get("thread_id"),
            ),
        ):
            logger.info(
                "Watch: dispatching workflow '%s' (event=%s, scope=%s, thread=%s, var_keys=%s)",
                request.selector,
                event.get("event_type"),
                event.get("scope_id"),
                event.get("thread_id"),
                sorted(request.vars) if request.vars else "none",
            )
            self._dispatched += 1
            watch_metric("dispatch_started", workflow=request.selector, event_type=event.get("event_type"))
            started = time.monotonic()
            # acks_late is a queue-level opt-in (see watch/queue.py); every other
            # caller (queue=None, or acks_late=False) skips this whole block, so
            # the default path pays zero extra Redis round-trips.
            acks_late = bool(self._queue is not None and self._queue.acks_late)
            try:
                already_completed = False
                if acks_late and request.dedup_key:
                    try:
                        already_completed = await self._queue.is_completed(request.dedup_key)
                    except Exception:
                        # Fail open, same as RedisDeduper.claim(): a marker-lookup
                        # blip must not block a legitimate run — worst case is the
                        # already-accepted occasional duplicate, not a stuck job.
                        logger.warning(
                            "Watch: is_completed check failed for '%s', proceeding as not completed",
                            request.selector,
                            exc_info=True,
                        )
                if already_completed:
                    # A redelivered duplicate whose original run already finished
                    # (crash happened between success and ack) — skip re-running.
                    outcome = "duplicate_skip"
                    logger.info("Watch: workflow '%s' already completed, skipping duplicate", request.selector)
                else:
                    delivered = settled is not None and await self._await_steered(request, settled)
                    paused = (
                        False if delivered else await self._run_turn(request, acks_late, holds_slot=settled is None)
                    )
                    self._ok += 1
                    outcome = "steered" if delivered else "paused_for_approval" if paused else "ok"
                    # A paused run is a clean dispatch, not a finished business
                    # outcome — skip the marker so a legitimate later redispatch
                    # sharing this dedup_key (e.g. a cron/Slack trigger polling
                    # the same approval thread) isn't silently treated as a
                    # duplicate of a run that hasn't actually completed yet.
                    if acks_late and request.dedup_key and not paused:
                        try:
                            await self._queue.mark_completed(request.dedup_key)
                        except Exception:
                            # Fail open: the workflow already succeeded, so this
                            # must not flip outcome/stats to failed. Worst case
                            # if this worker then crashes before ack is a
                            # redelivered duplicate run — the same residual risk
                            # acks_late already accepts, not a new one.
                            logger.warning(
                                "Watch: mark_completed failed for '%s' (a redelivery may re-run it)",
                                request.selector,
                                exc_info=True,
                            )
            except RunDeferred as exc:
                outcome = "deferred"
                logger.info("Watch: '%s' deferred (%s), leaving it pending", request.selector, exc)
            except Exception:
                self._failed += 1
                outcome = "failed"
                logger.exception(
                    "Watch: workflow '%s' failed (after %d attempt(s))", request.selector, self._retry_attempts
                )
                # Deliberately no ack on failure: under acks_late, this leaves the
                # entry pending so reclaim_pending() redelivers it (or dead-letters
                # it past max_deliveries) instead of losing it silently.
            else:
                # Own try/except, outside the block above: an ack RPC failure here
                # must not flip a successful (or duplicate-skipped) outcome to
                # "failed" — the workflow already ran (or correctly didn't need to).
                # A failed ack just leaves the entry pending for redelivery; the
                # completed-marker set above makes that redelivery a no-op duplicate
                # skip instead of a second real run.
                if acks_late:
                    try:
                        await self._queue.ack(request.entry_id)
                    except Exception:
                        logger.warning(
                            "Watch: ack failed for workflow '%s' (entry will be redelivered)",
                            request.selector,
                            exc_info=True,
                        )
            finally:
                # Unconditional, unlike the ack/marker logic above: a caller-supplied
                # completion hook (e.g. clearing a Slack "is working…" indicator) must
                # run whether the workflow succeeded or raised — a failed turn still
                # needs its progress UX cleared, exactly like the try/finally shape in
                # ai-agentic-bot's own startProgressUx(). Never part of the wire format
                # (see DispatchRequest.on_complete): under `abt watch consume` the worker
                # rebuilds it from the request's `progress` data.
                if request.on_complete is not None:
                    try:
                        await request.on_complete()
                    except Exception:
                        logger.warning(
                            "Watch: on_complete hook failed for workflow '%s'", request.selector, exc_info=True
                        )
            duration_ms = int((time.monotonic() - started) * 1000)
            logger.info("Watch: workflow '%s' %s in %dms", request.selector, outcome, duration_ms)
            watch_metric(
                "dispatch_completed",
                workflow=request.selector,
                event_type=event.get("event_type"),
                outcome=outcome,
                duration_ms=duration_ms,
                delivery_count=request.delivery_count,
            )
            if self._on_dispatch_complete is not None:
                try:
                    # May be a coroutine function: WorkerRunner's hook does its
                    # filesystem work in a worker thread so a gigabyte rmtree cannot
                    # stall this loop (and with it the health server). Sync hooks —
                    # every other caller, and the tests — still work unchanged.
                    hook_result = self._on_dispatch_complete()
                    if inspect.isawaitable(hook_result):
                        await hook_result
                except Exception:
                    # Best-effort by contract: cleanup must never turn a completed
                    # workflow into a reported failure. The periodic sweep will get
                    # whatever this missed.
                    logger.warning("Watch: post-dispatch cleanup failed for run_id=%s", run_id, exc_info=True)

    async def _run_request(self, request: DispatchRequest, *, acks_late: bool) -> bool:
        """Run one request; ``True`` if it paused for approval (see :meth:`_run_workflow`)."""
        from abt.integrations._resilience import is_retryable_error, with_retry_async

        if request.kind == KIND_AGENT:
            if self._invoke_runner is None:
                raise RuntimeError("Received an agent invoke request but this executor has no invoke runner")
            await self._invoke_runner(request)
            return False
        event = request.event
        thread_id = event_thread_key(event)
        # Serialize against any other dispatch sharing this thread_id —
        # two events on the same conversation must not both write the
        # same persistent checkpoint at once. A threadless event has no
        # shared state to protect, so it skips the lock entirely.
        lock = self._thread_lock(thread_id) if thread_id else nullcontext()
        # Re-run only on failures explicitly marked transient: a workflow
        # error is usually deterministic, and re-running it repeats its side
        # effects. Under acks_late the queue already redelivers failed entries
        # (up to max_deliveries), so in-process retries would multiply runs.
        async with lock:
            return await with_retry_async(
                lambda: self._run_workflow(request.vars, workflow_name=request.selector, thread_id=thread_id),
                attempts=1 if acks_late else self._retry_attempts,
                base_delay_seconds=_RETRY_BASE_DELAY_SECONDS,
                retry_on=is_retryable_error,
            )

    async def _run_turn(self, request: DispatchRequest, acks_late: bool, *, holds_slot: bool) -> bool:
        """Run *request* as a turn; a steered request took no slot at submit, so it takes one now."""
        if holds_slot:
            return await self._run_request(request, acks_late=acks_late)
        async with self._semaphore:
            self._in_use += 1
            try:
                return await self._run_request(request, acks_late=acks_late)
            finally:
                self._in_use -= 1

    async def _await_steered(self, request: DispatchRequest, settled: asyncio.Future[bool]) -> bool:
        """``True`` once a running agent has read the message; ``False`` when it has to run as its own turn."""
        while not await settled:
            # The run ended without reading it. Another run may have started on the thread since.
            again = self._steer_running(request)
            if again is None:
                return False
            settled = again
        return True

    def _steer_running(self, request: DispatchRequest) -> asyncio.Future[bool] | None:
        """Hand a chat message to the run already working on its thread; ``None`` to dispatch it as a turn.

        Every agent running on the thread reads it at its next model call (``steering`` middleware) instead of
        the message waiting for the run to finish. The returned future resolves ``True`` once an agent has read
        it, and ``False`` when the run ended without.
        """
        thread_id = steering_thread_key(request)
        if thread_id is None:
            return None
        text = str(request.event.get("text") or "").strip()
        loop = asyncio.get_running_loop()
        outcome: asyncio.Future[bool] = loop.create_future()

        def resolve(delivered: bool) -> None:
            if not outcome.done():
                outcome.set_result(delivered)

        def settle(delivered: bool) -> None:
            # The callbacks run on whichever thread the run ends on, which need not be this loop's.
            loop.call_soon_threadsafe(resolve, delivered)

        message = SteeringMessage(text, on_delivered=lambda: settle(True), on_undelivered=lambda: settle(False))
        if not steer(thread_id, message):
            return None
        logger.info("Watch: steered '%s' into the run in flight on thread %s", request.selector, thread_id)
        return outcome

    async def _run_workflow(
        self, resolved_vars: dict[str, str], *, workflow_name: str, thread_id: str | None = None
    ) -> bool:
        """Run the workflow via AbtRunner.ainvoke (same as CLI abt dispatch).

        *thread_id* is the event's checkpoint thread key (see
        :func:`~abt.watch.models.event_thread_key`); ``None`` means the event
        names no conversation and the run stays ephemeral.

        Returns ``True`` if the run paused for external HITL approval rather
        than reaching a real terminal outcome — a clean, successful dispatch
        (exit 0, no exception), but not a finished business workflow.
        """
        import json as json_mod

        from abt.commands.dispatch_run.types import WorkflowOutcome
        from abt.runner import AbtRunner

        runner = AbtRunner(project_root=str(self._project_root), **self._profile.runner_kwargs())
        # --no-progress is a CLI-only UI flag; the programmatic runner's parser
        # rejects it and ainvoke would return success=False without dispatching.
        args = ["dispatch", "-s", workflow_name]
        # Checkpoint under the event's own thread key, so a follow-up message or
        # reaction on the same thread resumes that conversation instead of
        # starting cold, and the project's configured backend (abt.yaml or
        # ABT_CHECKPOINT_BACKEND) actually applies to triggered runs. Forcing
        # --ephemeral here made every persistent-backend config silently inert.
        # A threadless event (a cron tick) keeps the old behaviour — without it a
        # persistent backend would raise CheckpointConfigError with nothing to key on.
        if thread_id:
            args.extend(["--thread-id", thread_id])
        else:
            args.append("--ephemeral")
        if resolved_vars:
            args.extend(["--vars", json_mod.dumps(resolved_vars)])
        # ainvoke returns AbtRunnerResult(success=False, exception=...) on failure
        # instead of raising — surface it so _dispatch logs the real cause rather
        # than a false "completed".
        result = await runner.ainvoke(args)
        if not result.success:
            raise result.exception or RuntimeError(f"Workflow '{workflow_name}' dispatch failed (success=False)")
        return getattr(result.result, "warning", "") == WorkflowOutcome.PAUSED.value

    async def drain(self) -> None:
        """Wait for all in-flight dispatches to complete."""
        if self._active_tasks:
            logger.info("Watch: draining %d in-flight dispatch(es)...", len(self._active_tasks))
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
