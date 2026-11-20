"""WorkerRunner — the execution plane for distributed `abt watch consume`.

Consumes normalized ``DispatchRequest``s from a queue and executes them via
``LocalExecutor``. No reconcile loop, no event sources, no manifest preload,
no trigger credentials, no selectors: workers are pure, identical, horizontally
scalable executors (competing consumers), by design — sharding lives entirely
on the trigger plane (``abt watch produce``), not here.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.commands.clean import RunPruneStats, prune_run_results
from abt.contracts.steering import set_steering_relay
from abt.infra.io.workspace import active_run_dirs
from abt.log import get_logger
from abt.watch._health import serve_health
from abt.watch.dispatcher import LocalExecutor, watch_metric
from abt.watch.invoke import AgentInvoker, QueueInvokeBackend, execute_invocation
from abt.watch.invoke_config import DEFAULT_MAX_RUN_SECONDS, DEFAULT_RUN_TTL_SECONDS, InvokeApiConfig
from abt.watch.models import AGENT_WIRE_KINDS, DispatchRequest
from abt.watch.run_store import RedisRunStore, RunStore
from abt.watch.runner import ProfileSelection, ensure_watch_logging
from abt.watch.sources.slack import clear_progress_from_wire
from abt.watch.steering_relay import RedisSteeringRelay

if TYPE_CHECKING:
    from abt.watch.http_app import AsgiServer

logger = get_logger(__name__)

_HYGIENE_INTERVAL = 300.0  # seconds between queue hygiene sweeps
_LAG_INTERVAL = 15.0  # health_status() is sync, so the queue lag it reports is refreshed on this cadence

#: Disk GC ticks faster than queue hygiene by default: the two have unrelated
#: natural frequencies, and kubelet likewise splits container GC (1m) from image
#: GC (5m) rather than sharing one housekeeping tick.
_RETENTION_SWEEP_INTERVAL = 60.0


@dataclass(frozen=True, slots=True)
class RunRetentionPolicy:
    """How much ``target/run_results/`` a worker keeps, and how often it checks.

    Everything unset means retention is **off**, not "keep zero" — a worker must
    never start GCing an operator's run history just because it was upgraded.
    """

    keep: int | None = None
    older_than_days: float | None = None
    max_total_bytes: int | None = None
    #: Always retain this many most-recent *failed* runs, even past ``keep``/age.
    #: The crashed run is the one someone will want to read.
    keep_failed: int | None = None
    #: Strip ``repos/`` (re-clonable git checkouts) from surviving runs. This is
    #: where nearly all the reclaimed bytes come from; the artifacts beside it are
    #: kilobytes of evidence and outlive it.
    reclaim_repos: bool = False
    sweep_interval: float = _RETENTION_SWEEP_INTERVAL

    def __post_init__(self) -> None:
        """Reject negative limits at construction.

        The CLI already constrains its flags, but ``run_retention=`` is a public SDK
        parameter, and the failure mode is the worst one this module has: a negative
        ``max_total_bytes`` makes the budget rule — the one rule allowed to override
        ``keep``/``keep_failed`` — evict every survivor on the first sweep, so a
        typo'd flag or env var silently deletes the whole run history including the
        failures that were explicitly protected. A non-positive ``sweep_interval``
        turns the retention loop into a busy spin over the disk.
        """
        for name in ("keep", "older_than_days", "max_total_bytes", "keep_failed"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"RunRetentionPolicy.{name} must be >= 0 or None, got {value!r}")
        if self.sweep_interval <= 0:
            raise ValueError(f"RunRetentionPolicy.sweep_interval must be > 0, got {self.sweep_interval!r}")

    @property
    def enabled(self) -> bool:
        return (
            self.keep is not None
            or self.older_than_days is not None
            or self.max_total_bytes is not None
            or self.reclaim_repos
        )

    def describe(self) -> str:
        """One-line summary for the startup log — an operator must be able to see
        what this worker will delete without reading the deployment manifest."""
        if not self.enabled:
            return "disabled"
        parts = [
            f"keep={self.keep}",
            f"max_age_days={self.older_than_days}",
            f"max_total_bytes={self.max_total_bytes}",
            f"keep_failed={self.keep_failed}",
            f"reclaim_repos={self.reclaim_repos}",
            f"every={self.sweep_interval}s",
        ]
        return ", ".join(parts)


def _then(
    first: Callable[[], Awaitable[None]] | None, second: Callable[[], Awaitable[None]]
) -> Callable[[], Awaitable[None]]:
    """A completion hook that runs *first* (when given) and then *second*, even if *first* fails."""

    async def both() -> None:
        try:
            if first is not None:
                await first()
        finally:
            await second()

    return both


class WorkerRunner:
    """Manages the consume-and-execute loop against a queue."""

    def __init__(
        self,
        project_root: Path,
        queue: Any,
        *,
        max_concurrent: int = 5,
        dispatch_retry_attempts: int = 3,
        shutdown_timeout: float = 30.0,
        health_port: int | None = None,
        hygiene_interval: float = _HYGIENE_INTERVAL,
        run_retention: RunRetentionPolicy | None = None,
        profile: ProfileSelection | None = None,
        invoke_api: InvokeApiConfig | None = None,
        invoke_max_run_seconds: float = DEFAULT_MAX_RUN_SECONDS,
    ) -> None:
        if invoke_api is not None and health_port is None:
            raise ValueError("invoke_api requires health_port: it is the port the invoke API listens on.")
        self._project_root = project_root
        self._profile = profile or ProfileSelection()
        self._queue = queue
        self._invoke_api = invoke_api
        # Every worker executes invoke requests, whether or not it serves the HTTP side: a fleet
        # mid-rollout has both kinds, and a request may be read by either.
        self._invoker = AgentInvoker(project_root, self._profile, max_run_seconds=invoke_max_run_seconds)
        self._run_store: RunStore | None = None
        self._http: AsgiServer | None = None
        self._warm_task: asyncio.Task[None] | None = None
        self._run_retention = run_retention
        self._last_prune: dict[str, Any] = {
            "removed": 0,
            "kept": 0,
            "freed_bytes": 0,
            "skipped_active": 0,
            "total_bytes": 0,
            "budget_bytes": run_retention.max_total_bytes if run_retention else None,
            "repos_reclaimed": 0,
            "last_sweep_ts": None,
        }
        # Cumulative, separate from _last_prune (which _prune_run_results rebuilds
        # wholesale each sweep): the job-boundary hook reclaims bytes the periodic
        # sweep never sees, and the docs promise /health shows retention working.
        self._boundary_repos_reclaimed = 0
        self._boundary_freed_bytes = 0
        self._retention_task: asyncio.Task[None] | None = None
        # One lock for both entry points. Now that the walk and the rmtree happen off
        # the event loop in worker threads, the periodic sweep and the job-boundary
        # hook really can run concurrently and rmtree overlapping trees. Held inside
        # the worker thread (see _sweep_locked), so it outlives cancellation of the
        # coroutine that started the sweep.
        self._retention_lock = threading.Lock()
        # Set after each completed periodic sweep. The sweep runs off the loop, so "the worker has run at
        # least one sweep" is not observable by reaching the next statement; this is the async form
        # of the ``last_sweep_ts`` that /health already exposes.
        self._sweep_completed = asyncio.Event()
        self._executor = LocalExecutor(
            project_root,
            max_concurrent=max_concurrent,
            retry_attempts=dispatch_retry_attempts,
            queue=queue,
            profile=profile,
            invoke_runner=self._run_invocation,
            on_dispatch_complete=(
                self._reclaim_run_repos if run_retention is not None and run_retention.reclaim_repos else None
            ),
        )
        self._shutdown_timeout = shutdown_timeout
        self._health_port = health_port
        self._hygiene_interval = hygiene_interval
        self._running = False
        self._stop_event: asyncio.Event | None = None
        self._health_server: asyncio.Server | None = None
        self._hygiene_task: asyncio.Task[None] | None = None
        self._lag_task: asyncio.Task[None] | None = None
        self._claim_task: asyncio.Task[None] | None = None
        self._queue_lag: int | None = None
        self._dlq_depth: int | None = None
        self._last_error: str | None = None

    @property
    def queue(self) -> Any:
        """The queue this worker consumes from (used by callers to ping/close it)."""
        return self._queue

    async def run(self) -> None:
        """Main loop: consume dispatch requests until :meth:`stop` is called."""
        from abt.infra.cli_logging import resolve_workspace_base, service_file_log_capture

        # The dispatches below share one ``abt.log``; the service owns it (the CLI already holds one).
        with service_file_log_capture(resolve_workspace_base(str(self._project_root), None)):
            await self._serve()

    async def _serve(self) -> None:
        ensure_watch_logging()
        self._running = True
        self._stop_event = asyncio.Event()
        logger.info("Worker: starting (project_root=%s)", self._project_root)
        logger.info(
            "Worker: run_results retention %s",
            self._run_retention.describe() if self._run_retention else "disabled",
        )
        # Next to the policy, and resolved the same way the sweep and the in-flight
        # registrations resolve it (AGENT_WORKSPACE_DIR over project_root). If those
        # ever diverge again, the pod's own logs are where you would see it.
        logger.info("Worker: run_results path %s", self._run_results_dir())

        if self._invoke_api is not None:
            await self._start_api()
        elif self._health_port is not None:
            self._health_server = await serve_health(self._health_port, self.health_status, name="Worker")

        # Messages for a thread this worker runs reach it from the producer through Redis, not the stream.
        steering_relay = RedisSteeringRelay(self._queue, self._process_steered)
        set_steering_relay(steering_relay)
        self._hygiene_task = asyncio.create_task(self._hygiene_loop())
        self._claim_task = asyncio.create_task(self._claim_loop()) if self._queue.acks_late else None
        self._lag_task = asyncio.create_task(self._lag_loop())
        if self._run_retention is not None and self._run_retention.enabled:
            self._retention_task = asyncio.create_task(self._retention_loop())

        try:
            # No `if not self._running: break` here, deliberately: RedisQueue.consume()
            # only rechecks its stop flag between whole XREADGROUP batches (up to
            # _READ_COUNT entries), not between individual entries within one already-
            # fetched batch. Those entries are already claimed in this consumer's PEL
            # (acks_late) the moment XREADGROUP returned them — bailing out mid-batch on
            # `stop()` would abandon them claimed-but-never-submitted, orphaned until the
            # passive reclaim floor eventually notices. `consume()`'s own generator
            # is what stops producing new batches once `stop()` sets the stop event.
            #
            # `_process_wire` usually just hands off to the executor's own bounded work
            # queue without waiting on the dispatch itself — cheap, negligible extra
            # shutdown time. But `LocalExecutor.submit()` deliberately blocks on its
            # concurrency semaphore when every slot is already busy, so once `stop()`
            # has been called, bound the *whole* remaining drain by one overall
            # `shutdown_timeout` deadline — not a fresh budget per entry, which would
            # let a batch with several still-claimed entries multiply the configured
            # timeout — rather than let a saturated executor stall shutdown past it.
            # An entry that can't be handed off in time stays claimed-but-unacked and is picked up by the
            # normal reclaim path.
            drain_deadline: float | None = None
            async for entry_id, wire in self._queue.consume(
                self._stop_event, batch_size=lambda: self._executor.available_slots
            ):
                if self._running:
                    await self._process_wire(entry_id, wire)
                    continue
                if drain_deadline is None:
                    drain_deadline = time.monotonic() + self._shutdown_timeout
                remaining = drain_deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "Worker: shutdown timeout (%.0fs) exceeded before draining batch entry %s — "
                        "left claimed-but-unsubmitted, will be reclaimed later",
                        self._shutdown_timeout,
                        entry_id,
                    )
                    break
                try:
                    await asyncio.wait_for(self._process_wire(entry_id, wire), timeout=remaining)
                except TimeoutError:
                    logger.warning(
                        "Worker: shutdown timeout (%.0fs) exceeded while draining an already-claimed "
                        "batch entry (%s) — left claimed-but-unsubmitted, will be reclaimed later",
                        self._shutdown_timeout,
                        entry_id,
                    )
                    break
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            # Re-raise after logging: RedisQueue.consume() already retries every
            # expected failure (bad reads, dropped group, connection blips)
            # internally with backoff, so an exception escaping it here means a
            # genuine bug — swallowing it would let the CLI process exit 0 after
            # an internal crash, hiding the failure from any exit-code-based
            # supervisor/k8s alerting. self._last_error is still set first for
            # anything that manages to query health_status() before exit.
            self._last_error = type(exc).__name__  # the message stays in the log below; see runner.py
            logger.exception("Worker: consume loop failed")
            raise
        finally:
            if self._hygiene_task is not None:
                self._hygiene_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._hygiene_task
            if self._lag_task is not None:
                self._lag_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._lag_task
            if self._retention_task is not None:
                self._retention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._retention_task
            try:
                # A run that ends hands back the messages nobody read as turns of their own, which are runs to wait for.
                await asyncio.wait_for(self._drain_runs(steering_relay), timeout=self._shutdown_timeout)
            except TimeoutError:
                logger.warning(
                    "Worker: shutdown timeout (%.0fs) exceeded — some dispatched tasks may be orphaned",
                    self._shutdown_timeout,
                )
            finally:
                set_steering_relay(None)
                # After the drain, not with the other loops: a draining run is still executing.
                if self._claim_task is not None:
                    self._claim_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._claim_task
            if self._health_server is not None:
                self._health_server.close()
                await self._health_server.wait_closed()
            await self._stop_api()
            # Unconditional, not just stop()'s doing: run() can also exit via
            # the queue's consume() generator ending on its own, cancellation
            # from outside stop() (bare task.cancel()), or the re-raised
            # exception above — any of which would otherwise leave
            # health_status() reporting running=true after the loop has
            # already unwound.
            self._running = False
            logger.info("Worker: stopped")

    def _store(self) -> RunStore:
        if self._run_store is None:
            ttl = self._invoke_api.run_ttl_seconds if self._invoke_api is not None else DEFAULT_RUN_TTL_SECONDS
            self._run_store = RedisRunStore(self._queue.client, ttl_seconds=ttl)
        return self._run_store

    async def _invoke_run_is_live(self, wire: dict[str, Any]) -> bool:
        """An entry past ``--max-deliveries`` whose run is waiting for a worker, or being executed by one, is not a
        poison entry: every redelivery it waited through counted against it, so under a backlog (or for a run longer
        than a few reclaim windows) it would otherwise be dead-lettered, and its run failed, while perfectly healthy.
        Only a run that was started and then lost its worker, repeatedly, is poison."""
        run_id = wire.get("run_id") if wire.get("kind") in AGENT_WIRE_KINDS else None
        if not isinstance(run_id, str):
            return False
        try:
            return await self._store().in_progress(run_id)
        except Exception:
            logger.warning("Worker: could not check whether run %s is alive", run_id, exc_info=True)
            return True  # unknown: leave it pending rather than dead-letter a run that may be wanted

    async def _fail_dead_lettered_run(self, wire: dict[str, Any]) -> None:
        """The queue gave up on an invoke entry (worker death or a poison input, ``--max-deliveries`` times):
        tell the caller instead of leaving the run ``running`` until its record expires."""
        run_id = wire.get("run_id") if wire.get("kind") in AGENT_WIRE_KINDS else None
        if not isinstance(run_id, str):
            return
        try:
            await self._store().abandon(run_id, "the run was abandoned after repeated failed attempts to execute it")
        except Exception:
            logger.warning("Worker: could not mark dead-lettered run %s as failed", run_id, exc_info=True)

    def readiness(self) -> tuple[int, dict[str, Any]]:
        """Ready to serve invoke traffic: consuming, and the project has compiled (until then every run fails)."""
        ready = self._running and self._last_error is None and self._invoker.ready
        return (200 if ready else 503), {
            "ready": ready,
            "invoke_ready": self._invoker.ready,
            "running": self._running,
            **self._invoker_revision(),
        }

    def _invoker_revision(self) -> dict[str, Any]:
        """The checkout invoke serves, and why it is not the live one when the live one failed to compile."""
        out: dict[str, Any] = {"invoke_revision": self._invoker.revision}
        if (error := self._invoker.refresh_error) is not None:
            out["invoke_refresh_error"] = error
        return out

    async def _drain_runs(self, steering_relay: RedisSteeringRelay) -> None:
        await self._executor.drain()
        # A turn handed back by one run is a run of its own, and can hand back another.
        while steering_relay.pending:
            await steering_relay.drain()
            await self._executor.drain()

    async def _run_invocation(self, request: DispatchRequest) -> None:
        await execute_invocation(self._store(), self._invoker, request)

    async def _start_api(self) -> None:
        """Serve ``/health`` plus the invoke API on ``health_port``: submit enqueues, poll reads the run store."""
        from abt.watch.http_app import AsgiServer, create_watch_app

        assert self._health_port is not None and self._invoke_api is not None  # validated in __init__
        app = create_watch_app(
            self.health_status,
            backend=QueueInvokeBackend(
                self._store(), self._queue, self._invoker, max_queue_lag=self._invoke_api.max_queue_lag
            ),
            auth_token=self._invoke_api.token,
            allow_unauthenticated=self._invoke_api.allow_unauthenticated,
            ready_status=self.readiness,
        )
        if not self._queue.acks_late:
            logger.warning(
                "Worker: --serve-api without --acks-late: a worker that dies mid-run loses the invoked run, which "
                "then stays queued/running until its record expires. Run --serve-api workers with --acks-late."
            )
        self._http = AsgiServer(app, self._health_port)
        await self._http.start()  # a taken port fails here, before the worker consumes anything
        self._warm_task = asyncio.create_task(self._invoker.warm_up())
        logger.info("Worker: HTTP API listening on port %d (invoke API enabled)", self._health_port)

    async def _stop_api(self) -> None:
        """Stop serving only after in-flight runs have drained, so callers can still poll their results."""
        if self._warm_task is not None:
            self._warm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._warm_task
        if self._http is not None:
            from abt.watch.http_app import HTTP_STOP_TIMEOUT_SECONDS

            await self._http.stop(timeout=HTTP_STOP_TIMEOUT_SECONDS)

    async def _process_steered(self, wire: dict[str, Any], done: Callable[[], Awaitable[None]]) -> None:
        """Submit a reply the producer handed over; *done* runs once an agent read it or it ran as a turn."""
        await self._process_wire(None, wire, on_settled=done)

    async def _process_wire(
        self,
        entry_id: str | None,
        wire: dict[str, Any],
        *,
        delivery_count: int = 1,
        on_settled: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Parse one wire payload and submit it. Shared by the main consume loop and the reclaim sweep.

        The reclaim sweep can hand back an entry this same worker is still
        dispatching (``XAUTOCLAIM`` only knows the entry has been idle too
        long, not whether the original dispatch — including its own
        ``--dispatch-retry-attempts`` backoff — is still legitimately
        running past ``--reclaim-idle-seconds``); skip a resubmit in that
        case rather than double-executing a workflow that hasn't even
        crashed.
        """
        if entry_id is not None and self._executor.is_in_flight(entry_id):
            logger.info("Worker: entry %s already in flight on this worker, skipping reclaimed resubmit", entry_id)
            return
        try:
            request = DispatchRequest.from_wire(wire, entry_id=entry_id, delivery_count=delivery_count)
        except Exception:
            logger.warning("Worker: malformed dispatch request, skipping", exc_info=True)
            if on_settled is not None:
                await on_settled()
            return
        logger.debug("Worker: received request for '%s' (delivery %d)", request.selector, delivery_count)
        if request.progress:
            # The producer's callback can't cross the queue, so rebuild it from the data it
            # sent. Done here, not in LocalExecutor, which stays unaware of sources and
            # credentials.
            request = replace(request, on_complete=partial(self._clear_progress, request))
        if on_settled is not None:
            request = replace(request, on_complete=_then(request.on_complete, on_settled))
        await self._executor.submit(request)

    async def _clear_progress(self, request: DispatchRequest) -> None:
        """Clear the indicator the producer set for *request*; runs as the dispatch's ``on_complete``.

        Credentials are resolved now rather than when the request was read, inside the
        dispatcher's fail-open hook, so a broken ``profiles.yaml`` costs a warning and
        never a finished dispatch.
        """
        progress = request.progress or {}
        namespace = progress.get("credentials")
        # With no active profile this reads profiles.yaml from disk; off the loop so a slow disk can't
        # stall the other dispatches this worker runs concurrently.
        credentials = await asyncio.to_thread(
            self._profile.credentials, self._project_root, namespace if isinstance(namespace, str) else None
        )
        await clear_progress_from_wire(
            progress, request.event, credentials=credentials, status_refs=self._queue, owner=request.selector
        )

    async def stop(self) -> None:
        """Signal graceful shutdown.

        Wakes the consume loop promptly, not instantly: RedisQueue.consume()
        may be mid-``BLOCK``, so this can take up to one read/block cycle
        (a few seconds) rather than returning control immediately.
        """
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()

    def _run_results_dir(self) -> Path:
        """``<workspace>/target/run_results``, resolved exactly once, one way.

        Same derivation the in-flight registrations use, so the sweep can never
        protect a directory in one tree while the clones land in another.
        """
        from abt.contracts.workspace import resolve_agent_workspace_dir

        return resolve_agent_workspace_dir(project_root=self._project_root) / "target" / "run_results"

    def _sweep_locked(self, *, block: bool, **kwargs: Any) -> RunPruneStats | None:
        """Run one ``prune_run_results`` sweep under the retention lock.

        Executes in a worker thread (both callers reach it via ``to_thread``), and
        that is exactly why the lock is a ``threading.Lock`` rather than an
        ``asyncio.Lock``: it has to span the filesystem work, not the coroutine
        waiting on it. Cancelling the retention task mid-``rmtree`` at shutdown
        unwinds the coroutine while the pool thread keeps deleting — Python cannot
        interrupt it — so an asyncio lock would be released right then, and the
        job-boundary reclaims that fire while ``drain()`` finishes the last
        dispatches would walk a tree that is actively vanishing. Today that only
        costs double-counted ``freed_bytes`` (every filesystem call in the sweep
        tolerates a racing delete), but "the sweep is single-threaded" is the
        invariant the two callers are written against, and it should not quietly
        stop holding in the one window nobody can reproduce.

        Returns ``None`` when *block* is false and a sweep is already in progress.
        That is the job-boundary hook: the periodic sweep runs with
        ``reclaim_repos`` on too, so it already covers every survivor this call
        would have touched, and queueing behind it would pin a pool thread per
        finishing dispatch to redo work in flight. The periodic sweep passes
        *block* true — it enforces the count/age/budget rules the hook does not,
        so skipping it would defer real GC by a whole interval.

        Both ``exclude`` and the run_results path are resolved here rather than
        passed in, so they are read at the moment the sweep actually runs.
        """
        if not self._retention_lock.acquire(blocking=block):
            return None
        try:
            return prune_run_results(self._run_results_dir(), exclude=active_run_dirs(), **kwargs)
        finally:
            self._retention_lock.release()

    async def _reclaim_run_repos(self) -> None:
        """Drop finished dispatches' clone caches immediately, at the job boundary.

        Deliberately id-less: ``AbtRunner.ainvoke()`` mints its own invocation
        run_id (``src/abt/runner/core.py``) that shadows the dispatcher's
        ``run_id_context_scope``, so the directory a given dispatch actually wrote
        to cannot be reconstructed from the run_id the dispatcher started with —
        probing a single guessed path silently reclaims nothing. Instead this
        reuses the same repos-only sweep the periodic retention loop runs
        (``prune_run_results`` with every keep/age/budget limit off), which lists
        ``run_results/`` rather than guessing a name. The periodic sweep would get
        here eventually, but "eventually" is up to one interval with
        ``max_concurrent`` clones landing in the meantime. Only ``repos/`` goes;
        run.log and run_results.json stay under the normal retention policy, so
        this never destroys evidence.

        Skips outright when the periodic sweep is already running, rather than
        queueing behind it: that sweep runs with ``reclaim_repos`` on too (the hook
        is only wired when the policy enables it), so it already covers every
        survivor this call would have touched. Waiting would only pin a worker
        thread to redo work that is in flight, and ``max_concurrent`` dispatches
        finishing together would each queue their own redundant pass.
        """
        stats = await asyncio.to_thread(
            self._sweep_locked,
            block=False,
            reclaim_repos=True,
            # Nothing here reads total_bytes, and measuring it walks every
            # survivor AND every excluded in-flight checkout — the single most
            # expensive thing in the sweep, paid on every dispatch completion.
            measure_total_bytes=False,
        )
        if stats is None:
            logger.debug("Worker: retention sweep already running, skipping job-boundary reclaim")
            return
        if stats.repos_reclaimed:
            self._boundary_repos_reclaimed += stats.repos_reclaimed
            self._boundary_freed_bytes += stats.freed_bytes
            logger.info(
                "Worker: reclaimed %d repo cache(s) (%d bytes) at job boundary",
                stats.repos_reclaimed,
                stats.freed_bytes,
            )
            watch_metric("run_repos_reclaimed", repos_reclaimed=stats.repos_reclaimed, freed_bytes=stats.freed_bytes)

    async def _prune_run_results(self) -> None:
        """Enforce the retention policy over ``<workspace>/target/run_results``.

        Off the event loop via ``to_thread``: ``prune_run_results`` does an
        ``os.walk`` over every survivor and ``shutil.rmtree`` of gigabyte trees, and
        ``serve_health`` shares this loop — a multi-second walk inline is a
        liveness-probe timeout and a pod restart.

        Guarded by ``_retention_lock``, shared with ``_reclaim_run_repos``: since
        both now yield, the two really can interleave and ``rmtree`` overlapping
        trees. (Before the job-boundary hook existed there was genuinely no second
        sweep to race with; that stopped being true, and moving off the loop removed
        the accidental single-threaded ordering that was covering for it.)
        """
        policy = self._run_retention
        if policy is None or not policy.enabled:
            return
        stats = await asyncio.to_thread(
            self._sweep_locked,
            block=True,
            keep=policy.keep,
            older_than_days=policy.older_than_days,
            max_total_bytes=policy.max_total_bytes,
            keep_failed=policy.keep_failed,
            reclaim_repos=policy.reclaim_repos,
        )
        if stats is None:  # unreachable: block=True always acquires
            return
        self._last_prune = {
            "removed": stats.removed,
            "kept": stats.kept,
            "freed_bytes": stats.freed_bytes,
            "skipped_active": stats.skipped_active,
            "total_bytes": stats.total_bytes,
            "budget_bytes": policy.max_total_bytes,
            "repos_reclaimed": stats.repos_reclaimed,
            "last_sweep_ts": time.time(),
        }
        if stats.removed or stats.repos_reclaimed:
            logger.info(
                "Worker: pruned %d run dir(s) and %d repo cache(s), kept %d, freed %d bytes, "
                "now using %d bytes, skipped %d in-flight",
                stats.removed,
                stats.repos_reclaimed,
                stats.kept,
                stats.freed_bytes,
                stats.total_bytes,
                stats.skipped_active,
            )
        # total_bytes/budget_bytes, not just what was freed: the alertable condition
        # is "approaching the ceiling", the way Prometheus pairs tsdb size with its
        # retention setting. A dashboard built only on deletions cannot tell the
        # difference between "healthy, nothing to do" and "wedged, deleting nothing".
        watch_metric(
            "run_results_pruned",
            removed=stats.removed,
            kept=stats.kept,
            freed_bytes=stats.freed_bytes,
            skipped_active=stats.skipped_active,
            total_bytes=stats.total_bytes,
            budget_bytes=policy.max_total_bytes,
            repos_reclaimed=stats.repos_reclaimed,
        )
        self._sweep_completed.set()

    async def _retention_loop(self) -> None:
        """Periodic ``run_results`` GC. Separate task and interval from
        ``_hygiene_loop``: queue hygiene is paced by ``--reclaim-idle-seconds``,
        disk GC by how fast jobs produce clones — unrelated concerns that should
        not share a tuning knob.

        Sweeps immediately on startup, then sleeps, for the same reason the
        hygiene loop does: a replacement pod inherits nothing, but a
        *restarted* process on a reused volume may inherit a full disk, and
        waiting out an interval before the first look is exactly wrong there.
        """
        policy = self._run_retention
        assert policy is not None  # only started when enabled
        try:
            while True:
                try:
                    await self._prune_run_results()
                except Exception:
                    logger.warning("Worker: run_results prune failed, will retry next interval", exc_info=True)
                await asyncio.sleep(policy.sweep_interval)
        except asyncio.CancelledError:
            pass

    async def _lag_loop(self) -> None:
        """Keep ``queue_lag`` and ``dlq_depth`` fresh; a failed lookup reports unknown rather than a stale number."""
        try:
            while True:
                try:
                    self._queue_lag = await self._queue.lag()
                except Exception:
                    self._queue_lag = None
                    logger.debug("Worker: queue lag lookup failed", exc_info=True)
                try:
                    self._dlq_depth = await self._queue.dlq_depth()
                except Exception:
                    self._dlq_depth = None
                    logger.debug("Worker: dead-letter depth lookup failed", exc_info=True)
                await asyncio.sleep(_LAG_INTERVAL)
        except asyncio.CancelledError:
            pass

    async def _keep_in_flight_claimed(self) -> None:
        await self._queue.keep_claimed(self._executor.in_flight_entry_ids())

    async def _claim_loop(self) -> None:
        """``acks_late`` only: keep the entries this worker is executing from looking abandoned.

        Runs on its own, faster clock than ``_hygiene_loop`` (whose interval is unrelated to
        ``--reclaim-idle-seconds``) so a long run is never reclaimed by another worker or
        dead-lettered while this worker is alive and executing it.
        """
        try:
            while True:
                await asyncio.sleep(self._queue.claim_refresh_seconds)
                try:
                    await self._keep_in_flight_claimed()
                except Exception:
                    logger.warning("Worker: could not refresh in-flight claims, will retry", exc_info=True)
        except asyncio.CancelledError:
            pass

    async def _hygiene_loop(self) -> None:
        """Runs forever until cancelled — one bad sweep must not silently kill
        housekeeping for the rest of the process lifetime (a Redis blip or a
        bug in hygiene_sweep would otherwise surface only as an unretrieved
        task-exception warning, with no visible symptom afterward).

        Also drains ``reclaim_pending()`` each tick — the ``acks_late``
        redelivery mechanism. A no-op when ``acks_late`` is off.

        Sweeps immediately on startup, *then* sleeps — not the reverse.
        A worker that only started its first sweep ``hygiene_interval`` seconds
        after its own boot added that whole interval on top of the queue's
        already-necessary ``reclaim_idle_seconds`` floor before it would ever
        even attempt to reclaim an entry orphaned by a *previous* worker's
        crash/eviction — the exact scenario a fresh replacement worker exists
        to fix quickly.
        """
        try:
            while True:
                try:
                    await self._queue.hygiene_sweep()
                except Exception:
                    logger.warning("Worker: hygiene sweep failed, will retry next interval", exc_info=True)
                try:
                    await self._keep_in_flight_claimed()
                    async for entry_id, wire, delivery_count in self._queue.reclaim_pending(
                        is_live=self._invoke_run_is_live,
                        is_owned=self._executor.is_in_flight,
                        on_dead_letter=self._fail_dead_lettered_run,
                    ):
                        await self._process_wire(entry_id, wire, delivery_count=delivery_count)
                except Exception:
                    logger.warning("Worker: reclaim sweep failed, will retry next interval", exc_info=True)
                await asyncio.sleep(self._hygiene_interval)
        except asyncio.CancelledError:
            pass

    def health_status(self) -> tuple[int, dict[str, Any]]:
        # Queue reads retry forever inside consume(), so an unreachable queue never sets _last_error;
        # the read-failure streak is the only signal that this worker has stopped receiving jobs.
        reads = self._queue.read_streak
        healthy = self._running and self._last_error is None and not reads.tripped
        # Fold the job-boundary hook's totals in: _last_prune only ever records the
        # periodic sweep, so without these an operator reading /health sees none of
        # the reclaim that happens at t+0 on every dispatch completion — which, with
        # reclaim_repos on, is where nearly all the bytes actually come from.
        run_results = dict(self._last_prune)
        run_results["boundary_repos_reclaimed"] = self._boundary_repos_reclaimed
        run_results["boundary_freed_bytes"] = self._boundary_freed_bytes
        payload: dict[str, Any] = {
            "healthy": healthy,
            "running": self._running,
            "last_error": self._last_error,
            "queue_consecutive_read_failures": reads.consecutive_failures,
            "queue_last_successful_read_at": reads.last_success_at,
            "run_results": run_results,
            "queue_lag": self._queue_lag,
            "dlq_depth": self._dlq_depth,
            **self._executor.stats(),
        }
        if self._invoke_api is not None:
            payload["invoke_ready"] = self._invoker.ready
            payload.update(self._invoker_revision())
        return (200 if healthy else 503, payload)
