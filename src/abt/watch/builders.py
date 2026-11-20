"""Runner-construction choke points for distributed watch mode.

``abt watch produce``/``abt watch consume`` (CLI, ``abt.cli.watch.produce``/``abt.cli.watch.consume``)
and the Python SDK (``abt.sdk.watch``) must wire the same objects — a
``RedisQueue``, a ``WatchRunner`` with a queue-backed sink/dedup, a
``LeaderElectedRunner``, or a ``WorkerRunner`` — identically. Duplicating that
wiring in two places risks the CLI and SDK silently drifting apart (e.g. one
surface forgetting ``health_port=None`` on the inner ``WatchRunner``, or
publishing profile env before constructing the worker). These two factories
are the single place it happens; both surfaces call them.

Imports of the wired classes are deliberately lazy (inside the function
bodies, not at module top) to match the existing convention in
``abt.cli.watch.produce``/``abt.cli.watch.consume`` — tests patch e.g.
``abt.watch.queue.RedisQueue`` at its definition module, which only takes
effect on a fresh ``from ... import ...`` at call time.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.watch.invoke_config import DEFAULT_MAX_RUN_SECONDS
from abt.watch.models import DEFAULT_COOLDOWN_SECONDS

if TYPE_CHECKING:
    from abt.watch.invoke_config import InvokeApiConfig
    from abt.watch.leader import LeaderElectedRunner
    from abt.watch.runner import ProfileSelection
    from abt.watch.worker import RunRetentionPolicy, WorkerRunner


def build_triggerer_runner(
    project_root: Path,
    queue_url: str,
    *,
    entrypoint_selectors: list[str] | None = None,
    watch_all: bool = False,
    tag_filter: list[str] | None = None,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    reconcile_interval: float = 60.0,
    use_partial_parse: bool = False,
    health_port: int | None = None,
    max_reconcile_failures: int = 3,
    replica_group: str | None = None,
    lease_seconds: float = 15.0,
    stream_maxlen: int = 10_000,
    profile: ProfileSelection | None = None,
) -> LeaderElectedRunner:
    """Build the trigger-plane runner: event sources -> queue, one active replica.

    Wraps a ``WatchRunner`` (queue-backed sink + dedup) in a
    ``LeaderElectedRunner`` so any number of replicas can run safely — Slack
    Socket Mode load-balances events across sockets sharing one app token, so
    only one replica may actually run sources at a time; the rest stand by.
    """
    if not entrypoint_selectors and not watch_all and not tag_filter:
        raise ValueError(
            "Specify entrypoint_selectors=[...], tag_filter=[...], or watch_all=True to trigger all entrypoints."
        )

    from abt.watch.leader import LeaderElectedRunner, default_group
    from abt.watch.queue import QueuePublisherSink, RedisDeduper, RedisQueue
    from abt.watch.runner import WatchRunner

    redis_queue = RedisQueue(queue_url, maxlen=stream_maxlen)
    group = replica_group or default_group(selectors=entrypoint_selectors, tags=tag_filter, watch_all=watch_all)
    holder_id = f"{socket.gethostname()}-{os.getpid()}"

    def _build_watch_runner() -> Any:
        # health_port=None: LeaderElectedRunner owns the health endpoint — it
        # must answer probes even on standby, before a WatchRunner exists.
        return WatchRunner(
            project_root,
            entrypoint_selectors=entrypoint_selectors,
            tag_filter=tag_filter,
            reconcile_interval=reconcile_interval,
            use_partial_parse=use_partial_parse,
            health_port=None,
            max_reconcile_failures=max_reconcile_failures,
            profile=profile,
            sink=QueuePublisherSink(redis_queue),
            dedup=RedisDeduper(redis_queue, cooldown_seconds=cooldown_seconds),
        )

    return LeaderElectedRunner(
        _build_watch_runner,
        redis_queue,
        group=group,
        holder_id=holder_id,
        lease_seconds=lease_seconds,
        health_port=health_port,
    )


def build_worker_runner(
    project_root: Path,
    queue_url: str,
    *,
    max_concurrent: int = 5,
    dispatch_retry_attempts: int = 3,
    shutdown_timeout: float = 30.0,
    health_port: int | None = None,
    worker_id: str | None = None,
    acks_late: bool = False,
    max_deliveries: int = 5,
    reclaim_idle_seconds: float = 300.0,
    completed_ttl_seconds: float = 600.0,
    hygiene_interval: float = 300.0,
    run_retention: RunRetentionPolicy | None = None,
    profile: ProfileSelection | None = None,
    invoke_api: InvokeApiConfig | None = None,
    invoke_max_run_seconds: float = DEFAULT_MAX_RUN_SECONDS,
) -> WorkerRunner:
    """Build the execution-plane runner: competing consumer over the queue.

    *invoke_api* additionally serves the agent invoke API on ``health_port``: submits are enqueued on the
    same queue and any worker runs them, with run state in Redis so any replica answers a poll. Every worker
    executes invoke runs whether or not it serves the API; *invoke_max_run_seconds* caps each one.
    """
    from abt.watch.queue import RedisQueue
    from abt.watch.runner import ProfileSelection
    from abt.watch.worker import WorkerRunner

    # Best-effort, once at startup (workers have no reconcile loop): without
    # this, LocalExecutor's AbtRunner has no profile env published anywhere in
    # this process, so any workflow depending on profile-scoped env vars (MCP
    # credential placeholders, etc.) fails to dispatch — found via live testing.
    (profile or ProfileSelection()).publish(project_root, component="Worker")

    redis_queue = RedisQueue(
        queue_url,
        consumer_name=worker_id,
        acks_late=acks_late,
        max_deliveries=max_deliveries,
        reclaim_idle_seconds=reclaim_idle_seconds,
        completed_ttl_seconds=completed_ttl_seconds,
    )
    return WorkerRunner(
        project_root,
        redis_queue,
        max_concurrent=max_concurrent,
        dispatch_retry_attempts=dispatch_retry_attempts,
        shutdown_timeout=shutdown_timeout,
        health_port=health_port,
        hygiene_interval=hygiene_interval,
        run_retention=run_retention,
        profile=profile,
        invoke_api=invoke_api,
        invoke_max_run_seconds=invoke_max_run_seconds,
    )
