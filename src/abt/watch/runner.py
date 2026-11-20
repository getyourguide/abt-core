"""Watch runner — reconciliation loop + event source management."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from abt.log import get_logger
from abt.sources.registry import format_thread_key
from abt.watch._health import serve_health
from abt.watch.dispatcher import Deduper, InMemoryDeduper, LocalExecutor, Sink, watch_metric
from abt.watch.models import DEFAULT_COOLDOWN_SECONDS, DispatchRequest, TriggerConfig
from abt.watch.queue import QueuePublisherSink
from abt.watch.sources._backoff import capped_exponential_backoff
from abt.watch.sources._slack_progress import NULL_PROGRESS_HANDLE, InProcessStatusRefs, ProgressHandle, StatusRefs
from abt.watch.sources.base import build_event_source
from abt.watch.sources.slack import SlackBoltEventSource

logger = get_logger(__name__)

_MAX_RAPID_RESTARTS = 3

# Hand-offs publish in order, so one stuck publish (Redis slow or down) holds every later one. Past this
# many the stream loop waits instead, which is the backpressure an inline publish always gave it.
_MAX_PENDING_HAND_OFFS = 256


def _resolve_trigger_raw(trigger_ref: Any, triggers: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve a workflow's ``trigger:`` ref against discovered standalone trigger resources.

    Returns the raw dict shape ``_collect_triggers`` expects, or ``None`` when the workflow
    has no trigger or the ref doesn't resolve to a known ``triggers/*.yaml`` resource.
    """
    if trigger_ref is None:
        return None
    ref_name = getattr(trigger_ref, "ref", None)
    if not ref_name:
        return None
    tr = triggers.get(ref_name)
    if tr is None:
        return None
    return {
        "name": tr.name,
        "type": tr.type,
        "credentials": tr.credentials_ns,
        "config": tr.config,
        "filter": tr.filter,
        "vars": dict(getattr(trigger_ref, "vars", {}) or {}),
        "enabled": tr.enabled,
    }


@dataclasses.dataclass(frozen=True)
class ProfileSelection:
    """Which ``profiles.yaml`` target watch re-reads, and whether its ``env:`` is published.

    Threaded from the CLI / SDK so every reload (reconcile, worker startup, trigger
    credentials) uses the caller's target instead of the default one.
    """

    target: str | None = None
    profiles_dir: str | Path | None = None
    publish_env: bool = True

    def load(self, project_root: Path, *, publish_env: bool) -> Any:
        from abt.profiles import load_profile

        return load_profile(project_root, target=self.target, profiles_dir=self.profiles_dir, publish_env=publish_env)

    def runner_kwargs(self) -> dict[str, Any]:
        """``AbtRunner`` kwargs that make a dispatched run use this selection.

        With no explicit target/profiles dir, the process-active profile is propagated
        instead, so in-process dispatch works with inline/SDK profiles that have no
        ``profiles.yaml`` on disk (``None`` falls back to the default disk target).
        """
        if self.target is None and self.profiles_dir is None:
            from abt.profiles._context import active_profile_or_none

            return {"profile": active_profile_or_none()}
        return {"target": self.target, "profiles_dir": self.profiles_dir}

    def publish(self, project_root: Path, *, component: str) -> None:
        """Publish the profile's ``env:`` block to ``os.environ``, best-effort.

        Anything that later compiles or dispatches needs this already done — MCP
        JSON placeholder resolution (``deep_resolve`` reads ``env_var(...)`` calls from
        ``os.environ``) and any other env-driven credential lookup assume the
        profile's env is published, same as a normal CLI invocation's
        ``RuntimeContext`` activation. Called every reconcile by ``WatchRunner`` and
        once at startup by ``abt watch consume``. Best-effort: a missing or broken
        ``profiles.yaml`` must not prevent startup/reconcile. A no-op when the caller
        opted out of publishing (SDK ``publish_profile_env=False``).
        """
        if not self.publish_env:
            return
        try:
            self.load(project_root, publish_env=True)
        except Exception:
            logger.debug("%s: could not publish profile env", component, exc_info=True)

    def credentials(self, project_root: Path, namespace: str | None) -> dict[str, Any]:
        """Resolve the credentials for a trigger's namespace.

        Prefers the process-active profile (set by ``activate_project`` /
        ``set_runtime``) so inline/SDK profiles work without a ``profiles.yaml``
        on disk; falls back to loading from disk only when no profile is active.
        Shared by the trigger plane (building event sources) and the worker (clearing
        a progress indicator), so both resolve a namespace identically.
        """
        if not namespace:
            return {}
        from abt.profiles._context import active_profile_or_none

        profile = active_profile_or_none()
        if profile is None:
            try:
                profile = self.load(project_root, publish_env=False)
            except FileNotFoundError:
                logger.warning(
                    "Watch: trigger references credentials '%s' but no profile is active and no "
                    "profiles.yaml was found — credentials will be empty",
                    namespace,
                )
                return {}
            except Exception:
                logger.warning(
                    "Watch: trigger references credentials '%s' but loading profiles.yaml failed — "
                    "credentials will be empty",
                    namespace,
                    exc_info=True,
                )
                return {}
        creds = profile.get_credentials(namespace)
        if not creds:
            logger.warning(
                "Watch: trigger references credentials '%s' but the profile resolved no values for it",
                namespace,
            )
        return creds


def ensure_watch_logging() -> None:
    """Give the watch service console logging unless the app already set it up.

    ``abt watch run`` (the CLI) configures logging before building the runner, and an
    SDK host app may configure its own. In both cases the root logger already has
    handlers and this is a no-op — we must not clobber a caller's configuration.

    But a long-running service that logs *nothing* is a footgun: launched via the
    SDK (``WatchRunner(...).run()``) with no logging configured, watch's records
    reach no handler and every INFO line — startup, reconcile heartbeat, dispatch,
    ``[WATCH_METRIC]`` — is silently dropped by ``logging.lastResort`` (WARNING+
    only). So when nothing is configured, install a sane default: INFO to the
    console, honoring ``ABT_LOG_LEVEL`` and ``ABT_JSON_LOGGING`` like the CLI.
    """
    import logging
    import os

    from abt.infra.cli_logging import configure_cli_logging, logging_handler_reachable

    # Walks the whole abt.watch -> abt -> root propagation chain, so a handler ANYWHERE watch
    # records would reach — the CLI's root handler, an embedder's handler on "abt", etc. — counts as
    # configured. Checking only the root logger would miss an "abt" handler and double-log. The
    # service's own ``abt.log`` capture does not count: it is a file, and the runners attach it
    # before they get here.
    if logging_handler_reachable("abt.watch"):
        return  # application already configured logging — leave it alone

    # Explicit None check (not ``or``): a valid NOTSET (0) must reach the handler,
    # not be treated as falsy and bumped to INFO. Unset/invalid names -> INFO.
    level = logging.getLevelNamesMapping().get(os.environ.get("ABT_LOG_LEVEL", "").strip().upper())
    if level is None:
        level = logging.INFO
    configure_cli_logging(debug=False, final_response=False, console_level=level)


class WatchRunner:
    """Manages event sources, reconciles against manifest, dispatches workflows."""

    def __init__(
        self,
        project_root: Path,
        *,
        entrypoint_selectors: list[str] | None = None,
        tag_filter: list[str] | None = None,
        max_concurrent: int = 5,
        dispatch_retry_attempts: int = 3,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        reconcile_interval: float = 60.0,
        use_partial_parse: bool = False,
        shutdown_timeout: float = 30.0,
        health_port: int | None = None,
        max_reconcile_failures: int = 3,
        profile: ProfileSelection | None = None,
        sink: Sink | None = None,
        dedup: Deduper | None = None,
    ) -> None:
        self._project_root = project_root
        self._profile = profile or ProfileSelection()
        self._selectors = entrypoint_selectors
        self._tag_filter = set(tag_filter) if tag_filter else None
        self._reconcile_interval = reconcile_interval
        self._use_partial_parse = use_partial_parse
        self._shutdown_timeout = shutdown_timeout
        self._health_port = health_port
        self._max_reconcile_failures = max_reconcile_failures
        # Dedup happens on the trigger plane, before a request is built, so a
        # duplicate never reaches the sink at all (standalone: in-memory dict;
        # `abt watch produce`: a shared Redis-backed deduper — see watch/queue.py).
        self._dedup: Deduper = dedup or InMemoryDeduper(cooldown_seconds)
        # Where normalized requests go: run them in-process (standalone,
        # default) or publish them to a queue (`abt watch produce`).
        self._sink: Sink = sink or LocalExecutor(
            project_root,
            max_concurrent=max_concurrent,
            retry_attempts=dispatch_retry_attempts,
            profile=self._profile,
        )
        self._active_sources: dict[str, Any] = {}
        self._local_status_refs = InProcessStatusRefs()
        self._active_triggers: dict[str, TriggerConfig] = {}
        self._active_configs: dict[str, str] = {}
        self._stream_tasks: dict[str, asyncio.Task[Any]] = {}
        self._health_server: asyncio.Server | None = None
        self._running = False
        # Set by stop() to wake the reconcile loop immediately instead of waiting
        # out the remaining reconcile_interval sleep. Created in run() so it binds
        # to the running loop (stop() may be scheduled from a signal handler).
        self._stop_event: asyncio.Event | None = None
        self._last_reconcile_at: float = 0.0
        self._last_reconcile_ok: bool = False
        self._consecutive_reconcile_failures: int = 0
        self._source_restart_counts: dict[str, int] = {}
        self._last_error: str | None = None

    @property
    def project_root(self) -> Path:
        """Root of the watched project."""
        return self._project_root

    async def run(self) -> None:
        """Main loop: reconcile periodically, stream events from all sources."""
        from abt.infra.cli_logging import resolve_workspace_base, service_file_log_capture

        # The dispatches below share one ``abt.log``; the service owns it (the CLI already holds one).
        with service_file_log_capture(resolve_workspace_base(str(self._project_root), None)):
            await self._serve()

    async def _serve(self) -> None:
        # Non-destructive: only configures logging if the app hasn't, so SDK
        # entrypoints aren't silent while the CLI / embedders keep their setup.
        ensure_watch_logging()
        self._running = True
        self._stop_event = asyncio.Event()
        logger.info("Watch: starting (reconcile_interval=%.0fs)", self._reconcile_interval)

        if self._health_port is not None:
            self._health_server = await serve_health(self._health_port, self.health_status, name="Watch")

        await self._reconcile()

        if not self._active_sources:
            logger.warning(
                "Watch: no active sources on first reconcile. Will keep trying every %.0fs.", self._reconcile_interval
            )

        try:
            while self._running:
                # Interruptible sleep: stop() sets the event so shutdown is
                # immediate instead of waiting out the full reconcile_interval.
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._reconcile_interval)
                except TimeoutError:
                    pass  # interval elapsed — time to reconcile
                if not self._running:
                    break
                try:
                    await self._reconcile()
                except Exception as exc:
                    self._last_reconcile_ok = False
                    # /health is unauthenticated and quotes this text verbatim, so record only the class; the
                    # message (which can echo a source line) is in the warning below.
                    self._last_error = type(exc).__name__
                    logger.warning("Watch: reconciliation failed, will retry", exc_info=True)
        except asyncio.CancelledError:
            pass
        finally:
            await self._stop_all()
            try:
                await asyncio.wait_for(self._sink.drain(), timeout=self._shutdown_timeout)
            except TimeoutError:
                logger.warning(
                    "Watch: shutdown timeout (%.0fs) exceeded — some dispatched tasks may be orphaned",
                    self._shutdown_timeout,
                )
            if self._health_server is not None:
                self._health_server.close()
                await self._health_server.wait_closed()
            # Unconditional, not just stop()'s doing: a bare task.cancel() from
            # outside stop() (the SDK's documented cancel-the-awaiting-task
            # path) would otherwise leave health_status() reporting
            # running=true after the loop has already unwound.
            self._running = False
            logger.info("Watch: stopped")

    async def stop(self) -> None:
        """Signal graceful shutdown. Wakes the reconcile loop immediately."""
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()

    async def _reconcile(self) -> None:
        """Compare desired triggers (manifest) vs running sources. Converge."""
        started = time.monotonic()
        triggers = await self._load_triggers()
        self._last_reconcile_at = time.time()
        self._last_reconcile_ok = triggers is not None
        if triggers is None:
            self._consecutive_reconcile_failures += 1
        else:
            self._consecutive_reconcile_failures = 0
            self._last_error = None  # recovered — don't latch a stale error into /status
            desired_names = set(triggers.keys())
            running_names = set(self._active_sources.keys())
            logger.debug("Watch: reconcile — desired=%s, running=%s", sorted(desired_names), sorted(running_names))

            for name in desired_names - running_names:
                await self._start_source(name, triggers[name])

            for name in running_names - desired_names:
                await self._stop_source(name)

            for name in running_names & desired_names:
                new_hash = self._config_hash(triggers[name])
                if new_hash != self._active_configs.get(name):
                    await self._stop_source(name)
                    await self._start_source(name, triggers[name])
                    logger.info("Watch: restarted source for '%s' (config changed)", name)

        # Heartbeat every cycle, including failed reconciles, so the log confirms
        # liveness (or a degraded state) even when idle. The paired gauge metric
        # makes saturation / reconcile-failure streaks alertable without polling.
        # Sink stats are generic (LocalExecutor: dispatched/ok/failed/in_flight;
        # QueuePublisherSink: published/publish_failed) — format generically rather
        # than assuming one sink's key names.
        s = self._sink.stats()
        reconcile_ms = int((time.monotonic() - started) * 1000)
        status = "healthy" if self._last_reconcile_ok else f"degraded ({self._last_error or 'reconcile failed'})"
        logger.info(
            "Watch %s: %d source(s), %s (reconcile %dms)",
            status,
            len(self._active_sources),
            ", ".join(f"{k}={v}" for k, v in s.items()),
            reconcile_ms,
        )
        watch_metric(
            "heartbeat",
            healthy=self._last_reconcile_ok,
            sources=len(self._active_sources),
            consecutive_reconcile_failures=self._consecutive_reconcile_failures,
            reconcile_ms=reconcile_ms,
            **s,
        )

    async def _start_source(self, name: str, trigger: TriggerConfig) -> None:
        """Start an event source and its streaming task."""
        try:
            credentials = self._resolve_credentials(trigger)
            source = build_event_source(trigger, credentials=credentials)
            await source.start()
            self._active_sources[name] = source
            self._active_triggers[name] = trigger
            self._active_configs[name] = self._config_hash(trigger)
            task = asyncio.create_task(self._stream_source(name, source))
            self._stream_tasks[name] = task
            logger.info("Watch: started source for workflow '%s' (type=%s)", name, trigger.type)
        except Exception:
            logger.error("Watch: failed to start source for '%s'", name, exc_info=True)

    async def _stop_source(self, name: str) -> None:
        """Stop an event source and cancel its streaming task."""
        task = self._stream_tasks.pop(name, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        source = self._active_sources.pop(name, None)
        if source:
            await source.stop()
        self._active_triggers.pop(name, None)
        self._active_configs.pop(name, None)
        self._source_restart_counts.pop(name, None)
        logger.info("Watch: stopped source for '%s'", name)

    async def _release_unsubmitted(self, dedup_key: str, dedup_token: str, progress_handle: ProgressHandle) -> None:
        """Undo what was taken for a request that never reached the sink.

        The dedup claim, or a redelivery of the event is dropped as a duplicate; and the
        indicator, which nothing else would clear since nothing will run the request. Both
        are best-effort by contract and never raise.
        """
        await self._dedup.release(dedup_key, dedup_token)
        await progress_handle.finish()

    async def _hand_off(
        self,
        request: DispatchRequest,
        *,
        dedup_token: str,
        progress_handle: ProgressHandle,
        progress_source: Any | None,
        after: asyncio.Task[None] | None = None,
    ) -> None:
        """Give *request* to the sink; never raises, and releases what it took if it never got there.

        `progress_source` is set when the request crosses the queue with an indicator. A worker
        can finish (or fail) before Slack has processed the set, and its clear would then land
        first and leave the indicator stuck. The local handle avoids that by awaiting the set
        inside finish(); a worker can't, so the set must have landed before the publish, and
        only what landed is described to it. `after` is the previous event's hand-off.
        """
        submitting = False
        try:
            if progress_source is not None:
                started = await progress_handle.settled()
                request = dataclasses.replace(request, progress=progress_source.progress_wire(started))
            if after is not None:
                # The sets run concurrently but the publishes must not: a slow set would otherwise let
                # a later message in the same thread overtake an earlier one on the stream. wait()
                # neither raises for `after` nor cancels it if this task is cancelled.
                await asyncio.wait([after])
            submitting = True
            await self._sink.submit(request)
        except asyncio.CancelledError:
            # Before the publish nothing is on the stream, so the claim and the indicator are ours to
            # undo. Cancelled mid-publish the entry may already be there, where its worker clears the
            # indicator; releasing the claim or clearing here would then allow a duplicate and drop
            # the indicator early.
            if not submitting:
                await self._release_unsubmitted(request.dedup_key, dedup_token, progress_handle)
            raise
        except Exception:
            # A failure can be ambiguous (XADD accepted, response lost), and then a worker still runs
            # the request: releasing the claim allows a duplicate and clearing drops the indicator
            # early. Keeping them instead would drop the user's message whenever Redis really was
            # down, which is worse than a rare duplicate run.
            logger.error("Watch: event dropped, submit failed for '%s'", request.selector, exc_info=True)
            watch_metric("submit_failed", workflow=request.selector, source_type=request.event.get("source_type", ""))
            await self._release_unsubmitted(request.dedup_key, dedup_token, progress_handle)
            return
        self._source_restart_counts[request.selector] = 0

    async def _stream_source(self, workflow_name: str, source: Any) -> None:
        """Stream events from one source, normalize into a DispatchRequest, submit to the sink.

        This is the choke point: dedup + vars resolution happen here, on the
        trigger plane, before the sink ever sees the request — so a duplicate
        never reaches execution, and a queue-based sink (`abt watch produce`)
        never needs trigger config at all.
        """
        trigger_config = self._active_triggers.get(workflow_name, TriggerConfig())
        hand_offs: set[asyncio.Task[None]] = set()
        previous: asyncio.Task[None] | None = None
        try:
            async for event in source.stream():
                if not self._running:
                    break
                # workflow_name is part of the key: two different workflows both
                # triggered off the same channel/thread (e.g. two Slack automations
                # on #general) must not suppress each other — the cooldown is
                # per-workflow, not global across every trigger in the process.
                # event_id is part of the key too, alongside thread_id, not instead
                # of it: thread_id alone collapses every reply in a thread into one
                # key (two distinct @bot mentions in the same thread within the
                # cooldown window would otherwise look identical); event_id alone
                # would lose "redelivery of the very same event during the cooldown
                # is still a duplicate" — the case the cooldown was designed for.
                dedup_key = (
                    f"{workflow_name}:"
                    f"{format_thread_key(event.source_type, event.scope_id or '', event.thread_id or '')}:"
                    f"{event.event_id or ''}"
                )
                dedup_token = await self._dedup.claim(dedup_key)
                if dedup_token is None:
                    # INFO, not DEBUG: a suppressed event is a user-visible "the bot
                    # ignored me" — this must show up in production logs, not just
                    # when someone happens to be running at DEBUG.
                    logger.info("Watch: skipping duplicate event %s (cooldown)", dedup_key)
                    watch_metric("dedup_skipped", workflow=workflow_name, source_type=event.source_type)
                    self._source_restart_counts[workflow_name] = 0
                    continue
                resolved_vars = event.resolve_vars(trigger_config.vars) if trigger_config.vars else {}
                # start_progress is a source capability only SlackBoltEventSource has
                # today — an isinstance check (rather than getattr duck-typing) so a
                # plain MagicMock() source in tests doesn't spuriously satisfy it via
                # Mock's auto-attribute creation.
                #
                # The sink decides *how* the indicator gets cleared. A LocalExecutor
                # (abt watch run) runs the workflow in this process, so it can hold the
                # handle's finish() as a callback. A QueuePublisherSink (abt watch produce)
                # only sends request.to_wire(), which can't carry a callback — a separate
                # `abt watch consume` process runs the workflow later — so the request
                # carries plain data instead and that process clears it. Any other Sink
                # gets no indicator: nothing says it would ever clear one.
                local = isinstance(self._sink, LocalExecutor)
                wire = isinstance(self._sink, QueuePublisherSink)
                with_progress = isinstance(source, SlackBoltEventSource) and (local or wire)
                on_complete = None
                progress_handle = NULL_PROGRESS_HANDLE
                if with_progress:
                    # Where the thread-status count lives: here for a local run, in Redis when the
                    # workers are other processes.
                    status_refs: StatusRefs = (
                        self._sink.queue if isinstance(self._sink, QueuePublisherSink) else self._local_status_refs
                    )
                    progress_handle = await source.start_progress(event, status_refs=status_refs, owner=workflow_name)
                    if local:
                        on_complete = progress_handle.finish
                request = DispatchRequest(
                    selector=workflow_name,
                    vars=resolved_vars,
                    dedup_key=dedup_key,
                    event=dataclasses.asdict(event),
                    on_complete=on_complete,
                )
                progress_source = source if wire and progress_handle is not NULL_PROGRESS_HANDLE else None
                hand_off = self._hand_off(
                    request,
                    dedup_token=dedup_token,
                    progress_handle=progress_handle,
                    progress_source=progress_source,
                    after=previous,
                )
                if progress_source is None:
                    await hand_off
                else:
                    # Waiting for Slack to confirm the set must not hold up the next event: a
                    # burst of messages would otherwise queue behind one Slack round trip each.
                    previous = asyncio.create_task(hand_off)
                    hand_offs.add(previous)
                    previous.add_done_callback(hand_offs.discard)
                    if len(hand_offs) >= _MAX_PENDING_HAND_OFFS:
                        await asyncio.wait([previous])
            await asyncio.gather(*hand_offs)
        except asyncio.CancelledError:
            # Reload or stop. Each hand-off releases its own claim and indicator if it is still
            # waiting on Slack, and leaves a request that is mid-publish alone. Awaiting them keeps
            # this frame, which holds the only strong reference, alive until that cleanup is done.
            for task in hand_offs:
                task.cancel()
            await asyncio.gather(*hand_offs, return_exceptions=True)
        except Exception:
            await asyncio.gather(*hand_offs, return_exceptions=True)
            restart_count = self._source_restart_counts.get(workflow_name, 0)
            if restart_count < _MAX_RAPID_RESTARTS and self._running:
                self._source_restart_counts[workflow_name] = restart_count + 1
                # capped_exponential_backoff floors the delay at its `interval` arg (5.0
                # here), which would violate `self._reconcile_interval` as a cap if that's
                # configured below 5s. Re-apply it as an outer min instead of passing
                # cap=self._reconcile_interval directly, matching the original
                # min(5.0 * 2**restart_count, self._reconcile_interval) exactly.
                delay = min(capped_exponential_backoff(5.0, restart_count), self._reconcile_interval)
                logger.warning(
                    "Watch: source stream error for '%s', restarting in %.0fs (attempt %d/%d)",
                    workflow_name,
                    delay,
                    restart_count + 1,
                    _MAX_RAPID_RESTARTS,
                    exc_info=True,
                )
                await asyncio.sleep(delay)
                # Reconcile may have replaced the source during the sleep; only
                # restart if the source instance is still the same one that failed.
                if self._running and self._active_sources.get(workflow_name) is source:
                    task = asyncio.create_task(self._stream_source(workflow_name, source))
                    self._stream_tasks[workflow_name] = task
            else:
                logger.exception(
                    "Watch: source stream error for '%s' (max restarts reached, will restart on next reconcile)",
                    workflow_name,
                )
                source = self._active_sources.pop(workflow_name, None)
                if source is not None:
                    try:
                        await source.stop()
                    except Exception:
                        logger.warning("Watch: failed to stop source '%s'", workflow_name, exc_info=True)
                self._active_triggers.pop(workflow_name, None)
                self._active_configs.pop(workflow_name, None)
                self._stream_tasks.pop(workflow_name, None)
                self._source_restart_counts.pop(workflow_name, None)

    def health_status(self) -> tuple[int, dict[str, Any]]:
        """Compute health status. Returns (http_code, payload)."""
        now = time.time()
        sources = len(self._active_sources)
        # Sink stats merge directly — LocalExecutor contributes dispatched/ok/failed/
        # in_flight, QueuePublisherSink contributes published/publish_failed. No fixed
        # schema: the payload reflects whichever sink this runner actually has.
        stats = self._sink.stats()
        reconcile_ago = now - self._last_reconcile_at if self._last_reconcile_at else -1
        stale_threshold = self._reconcile_interval * 2.5

        # Liveness = "event loop running + reconcile not persistently broken + not stale".
        # Transient compile failures are tolerated up to max_reconcile_failures consecutive
        # before flipping unhealthy — prevents k8s from killing a pod whose Slack socket
        # is healthy just because a remote MCP or GitHub call failed during reconcile.
        reconcile_tolerable = (
            self._last_reconcile_ok or self._consecutive_reconcile_failures < self._max_reconcile_failures
        )
        # A sink that cannot publish drops every event while reconcile still looks fine.
        sink_ok = not (isinstance(self._sink, QueuePublisherSink) and self._sink.streak.tripped)
        healthy = (
            self._running
            and reconcile_tolerable
            and sink_ok
            and (reconcile_ago < stale_threshold or self._last_reconcile_at == 0)
        )

        payload = {
            "healthy": healthy,
            "sources": sources,
            **stats,
            "last_reconcile_at": round(self._last_reconcile_at, 1) if self._last_reconcile_at else None,
            "last_reconcile_ago_s": round(reconcile_ago, 1) if reconcile_ago >= 0 else None,
            "last_reconcile_ok": self._last_reconcile_ok,
            "consecutive_reconcile_failures": self._consecutive_reconcile_failures,
            "last_error": self._last_error,
            "running": self._running,
        }
        return (200 if healthy else 503, payload)

    async def _stop_all(self) -> None:
        """Stop all active sources and cancel their tasks."""
        names = list(self._active_sources.keys())
        for name in names:
            await self._stop_source(name)

    async def _load_triggers(self) -> dict[str, TriggerConfig] | None:
        """Resolve trigger configs for the reconcile loop. Returns None on failure.

        Reads ``workflows/*.yaml`` + ``triggers/*.yaml`` directly, skipping ``compile_manifest``.
        """
        from abt.project import clear_abt_yaml_cache

        # Re-runs every reconcile (not just once) so profile env changes are
        # picked up without a restart.
        self._profile.publish(self._project_root, component="Watch")

        if not self._use_partial_parse:
            clear_abt_yaml_cache()

        return await self._load_triggers_via_documents()

    async def _load_triggers_via_documents(self) -> dict[str, TriggerConfig] | None:
        """Trigger-plane path: parse ``agents/**/*.md`` + ``workflows/*.yaml`` + ``triggers/*.yaml``
        — no manifest compile, no context fetch.

        The loop reads each workflow's ``trigger:`` ref against the standalone trigger resource
        it points at. It must not pay to resolve every agent's external context (GitHub/Confluence/
        S3): that did per-reconcile network I/O with retry backoff (risking leader-lease flap)
        and was the sole reason a fetch here needed an active profile (the ``ProfileError``
        retries).
        """
        from abt.artifacts.discovery import AgentDiscovery
        from abt.artifacts.prompts import discover_prompt_markdown_files
        from abt.exposures import discover_exposures
        from abt.project import ProjectContext
        from abt.sources import apply_abt_yaml_source_overrides, discover_sources
        from abt.triggers import discover_triggers
        from abt.workflows import discover_workflows

        def _discover() -> dict[str, TriggerConfig]:
            # Absolute root: ProjectContext.from_root yields absolute dirs, and the
            # discovery helpers below compute path.relative_to(project_root) — a
            # relative root would raise.
            root = self._project_root.absolute()
            ctx = ProjectContext.from_root(root)
            nodes = AgentDiscovery(agents_dir=ctx.agents_dir, base_dir=root).discover()
            triggers = discover_triggers(ctx.triggers_dir, project_name=root.name, project_root=root)
            sources = apply_abt_yaml_source_overrides(
                discover_sources(ctx.sources_dir, project_name=root.name, project_root=root), root
            )
            prompts = discover_prompt_markdown_files(ctx.prompts_dir, project_name=root.name, project_root=root)
            exposures = discover_exposures(ctx.exposures_dir, project_name=root.name, project_root=root)
            workflows = self._discover_workflows_for_watch(
                discover_workflows,
                root,
                known_agents=set(nodes),
                known_sources=set(sources),
                known_prompts=set(prompts),
                known_exposures=set(exposures),
                workflows_dir=ctx.workflows_dir,
            )
            workflow_items: Iterable[tuple[str, list[str], dict[str, Any] | None]] = (
                (name, list(workflow.tags), _resolve_trigger_raw(workflow.trigger, triggers))
                for name, workflow in workflows.items()
            )
            return self._collect_triggers(workflow_items)

        try:
            # Off the event loop: pure local disk reads, but a large agents/ or
            # triggers/ dir still shouldn't stall the leader-election tick.
            return await asyncio.get_running_loop().run_in_executor(None, _discover)
        except Exception as exc:
            self._last_error = f"trigger discovery failed: {type(exc).__name__}"
            logger.warning("Watch: trigger discovery failed during reconciliation", exc_info=True)
            return None

    @staticmethod
    def _discover_workflows_for_watch(
        discover_workflows_fn: Callable[..., dict[str, Any]],
        root: Path,
        *,
        known_agents: set[str],
        known_sources: set[str] = frozenset(),
        known_prompts: set[str] = frozenset(),
        known_exposures: set[str] = frozenset(),
        workflows_dir: Path,
    ) -> dict[str, Any]:
        """Best-effort ``workflows/`` discovery for the trigger plane.

        A malformed workflow file must not take down agent-trigger watching too — logs and
        degrades to "no workflow triggers this reconcile" instead of failing ``_load_triggers``
        outright (unlike a compile error elsewhere, this one is scoped to workflow discovery only).
        """
        try:
            result: dict[str, Any] = discover_workflows_fn(
                root,
                project_name=root.name,
                known_agents=known_agents,
                known_sources=known_sources,
                known_prompts=known_prompts,
                known_exposures=known_exposures,
                workflows_dir=workflows_dir,
            )
            return result
        except Exception:
            logger.warning("Watch: workflows/ discovery failed — no workflow triggers this reconcile", exc_info=True)
            return {}

    def _collect_triggers(
        self, items: Iterable[tuple[str, list[str], dict[str, Any] | None]]
    ) -> dict[str, TriggerConfig]:
        """Apply selector/tag filtering and build ``TriggerConfig``s. Shared by both load paths.

        Skips ``enabled: false`` triggers and logs how many were
        skipped, so a dormant trigger is never a silent mystery.
        """
        triggers: dict[str, TriggerConfig] = {}
        skipped_disabled = 0
        for wf_name, tags, trigger_raw in items:
            if self._selectors and wf_name not in self._selectors:
                continue
            if self._tag_filter and not self._tag_filter.issubset(set(tags or [])):
                continue
            if not isinstance(trigger_raw, dict):
                continue
            if not trigger_raw.get("enabled", False):
                skipped_disabled += 1
                continue
            triggers[wf_name] = TriggerConfig(
                name=trigger_raw.get("name", wf_name),
                type=trigger_raw.get("type", ""),
                credentials=trigger_raw.get("credentials"),
                config=trigger_raw.get("config", {}),
                filter=trigger_raw.get("filter", {}),
                vars=trigger_raw.get("vars", {}),
                enabled=True,
            )
        if skipped_disabled:
            logger.info("Watch: %d trigger(s) skipped (enabled: false)", skipped_disabled)
        return triggers

    def _resolve_credentials(self, trigger: TriggerConfig) -> dict[str, Any]:
        """Resolve credentials for the trigger's namespace (see :meth:`ProfileSelection.credentials`)."""
        return self._profile.credentials(self._project_root, trigger.credentials)

    @staticmethod
    def _config_hash(trigger: TriggerConfig) -> str:
        raw = json.dumps(
            {
                "type": trigger.type,
                "credentials": trigger.credentials,
                "config": trigger.config,
                "filter": trigger.filter,
                "vars": trigger.vars,
            },
            sort_keys=True,
        )
        return hashlib.md5(raw.encode()).hexdigest()  # noqa: S324
