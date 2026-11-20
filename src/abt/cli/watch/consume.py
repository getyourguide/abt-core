"""CLI command: abt watch consume — consumes and executes dispatch requests from a queue."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from abt.cli.watch._service import (
    build_invoke_api_config,
    configure_service_logging,
    invoke_api_options,
    profile_selection,
    run_watch_service,
    watch_profile_options,
)
from abt.log import get_logger

logger = get_logger(__name__)


@click.command(
    "consume",
    help=(
        "Consume normalized dispatch requests published by `abt watch produce` and execute "
        "them via `abt dispatch`. Competing consumers: run any number of identical consumer "
        "processes, each takes whatever job comes next — no selectors, no manifest preload, "
        "no trigger credentials. Requires the 'queue' extra: uv pip install 'abt-core[queue] @ git+https://github.com/getyourguide/abt-core.git'. "
        "With --serve-api, this worker also serves the agent-invoke HTTP API for the whole fleet "
        "(also needs the 'serve' extra)."
    ),
)
@click.option(
    "--queue",
    envvar="ABT_WATCH_QUEUE",
    required=True,
    help="Queue URL, e.g. redis://host:6379. Also reads ABT_WATCH_QUEUE.",
)
@click.option("--max-concurrent", type=int, default=5, help="Max parallel agent dispatches.")
@click.option(
    "--dispatch-retry-attempts",
    type=click.IntRange(min=1),
    default=3,
    envvar="ABT_WATCH_DISPATCH_RETRY_ATTEMPTS",
    help="Attempts per agent dispatch on transient integration errors (exponential backoff); 1 under --acks-late. Also reads ABT_WATCH_DISPATCH_RETRY_ATTEMPTS.",
)
@click.option(
    "--shutdown-timeout", type=float, default=30.0, help="Seconds to wait for in-flight dispatches on shutdown."
)
@click.option(
    "--acks-late/--no-acks-late",
    envvar="ABT_WATCH_ACKS_LATE",
    default=False,
    help=(
        "Ack only after the agent run finishes, not on read (Celery's acks_late=True): a "
        "crashed/evicted worker's job is redelivered to another worker instead of lost. "
        "Default is fire-and-forget (cheaper; a mid-run crash loses the job). Must be set "
        "the same way on every `consume` replica sharing a queue. Also reads ABT_WATCH_ACKS_LATE."
    ),
)
@click.option(
    "--max-deliveries",
    type=click.IntRange(min=1),
    default=5,
    help="--acks-late only: after this many redelivery attempts, dead-letter to <queue>:dlq instead of retrying forever.",
)
@click.option(
    "--reclaim-idle-seconds",
    type=click.FloatRange(min=0, min_open=True),
    default=300.0,
    help=(
        "--acks-late only: how long a worker may go silent before another worker reclaims its job. "
        "A live worker refreshes its running jobs every third of this, so a run may outlast it; "
        "keep it above 60 seconds: more than 1.5 times the longest event-loop stall (30 seconds) plus Redis latency, and the invoke lease."
    ),
)
@click.option(
    "--completed-ttl-seconds",
    type=float,
    default=600.0,
    help=(
        "--acks-late only: how long the duplicate-skip marker survives after an agent run "
        "finishes. Must be greater than --reclaim-idle-seconds, or the marker can expire "
        "before a redelivered duplicate ever checks it, silently reopening the duplicate-run "
        "window this is meant to close."
    ),
)
@click.option(
    "--hygiene-interval",
    type=float,
    default=300.0,
    help=(
        "Seconds between queue hygiene sweeps (ghost-entry GC, idle consumer cleanup, and "
        "--acks-late reclaim of orphaned jobs). The first sweep always runs immediately on "
        "startup, not after waiting one interval — a freshly-started worker replacing one "
        "killed mid-run reclaims that worker's orphaned jobs right away instead of adding "
        "this interval on top of --reclaim-idle-seconds."
    ),
)
@click.option(
    "--prune-run-results/--no-prune-run-results",
    default=None,
    help=(
        "Prune old target/run_results/<run_id>/ directories every "
        "--run-results-sweep-interval seconds (plus a repos-only pass when each job "
        "finishes, unless --no-reclaim-repos-cache). On by "
        "default: `watch consume` is meant to run unattended, and nothing else deletes "
        "these — a long-lived worker otherwise grows one run directory (including any "
        "cloned repos) per job forever. Turn off to keep every run's artifacts for "
        "debugging. Default: config.watch.retention.prune in abt.yaml, else on."
    ),
)
@click.option(
    "--keep-runs",
    type=click.IntRange(min=0),
    default=None,
    help=(
        "Keep at least the N most recent run directories. Ignored with "
        "--no-prune-run-results. Default: config.watch.retention.keep_runs in abt.yaml, else 20."
    ),
)
@click.option(
    "--run-results-max-age-hours",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Also keep any run directory younger than this, even beyond --keep-runs. "
        "Ignored with --no-prune-run-results. Default: config.watch.retention.max_age_hours, else 24."
    ),
)
@click.option(
    "--run-results-max-total-mb",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Hard ceiling on total run_results size. Unlike the other limits this one "
        "EVICTS: once the surviving runs exceed it, the oldest are deleted even if "
        "--keep-runs, --keep-failed-runs, or --run-results-max-age-hours would have "
        "kept them. A run still in flight is never evicted. Sized for a small "
        "container volume — the default assumes run_results shares a few-GB disk "
        "with your checkout and packages. Default: config.watch.retention.max_total_mb, else 512."
    ),
)
@click.option(
    "--keep-failed-runs",
    type=click.IntRange(min=0),
    default=None,
    help=(
        "Always keep this many most-recent FAILED runs, even past --keep-runs and "
        "--run-results-max-age-hours. Without this, plain age ordering deletes the "
        "log of the job that crashed an hour ago while keeping twenty successful "
        "ones — backwards from what you need at 3am. Default: "
        "config.watch.retention.keep_failed_runs, else 10."
    ),
)
@click.option(
    "--reclaim-repos-cache/--no-reclaim-repos-cache",
    default=None,
    help=(
        "Delete a finished run's repos/ git checkouts, immediately when the dispatch "
        "ends and again on each sweep. This is where nearly all reclaimed space comes "
        "from: the checkouts are gigabytes and re-clonable, while the run.log and "
        "run_results.json beside them are kilobytes of evidence kept under the normal "
        "retention limits. Turn off if you need to inspect checkouts post-run. Default: "
        "config.watch.retention.reclaim_repos_cache, else on."
    ),
)
@click.option(
    "--run-results-sweep-interval",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    help=(
        "Seconds between run_results retention sweeps. Deliberately separate from "
        "--hygiene-interval, which is paced by queue reclaim timing: tuning how long "
        "a peer's job may sit unacked should not silently change how fast your disk "
        "fills. Default: config.watch.retention.sweep_interval_seconds, else 60."
    ),
)
@click.option(
    "--health-port",
    type=int,
    default=None,
    help="Port for the health endpoint (K8s probes). Also the HTTP port for --serve-api, which requires it.",
)
@click.option(
    "--serve-api",
    is_flag=True,
    default=False,
    help=(
        "Expose the HTTP agent-invoke API (submit, poll and cancel a run: /api/agents/{name}/invoke, "
        "/runs/{run_id}, /runs/{run_id}/cancel) on --health-port. "
        "Public agents only; requires the 'serve' extra."
    ),
)
@click.option(
    "--invoke-max-run-seconds",
    type=click.FloatRange(min=1, min_open=False),
    envvar="ABT_WATCH_INVOKE_MAX_RUN_SECONDS",
    default=3600.0,
    show_default=True,
    help=(
        "Wall-clock ceiling for one invoked agent run this worker executes (whether or not it serves --serve-api "
        "itself); a run over it is cancelled and recorded as failed. A backstop behind the agent's own run_timeout "
        "middleware: without it an agent that never returns holds a --max-concurrent slot and its lease forever. "
        "Set it the same on every consume replica. Also reads ABT_WATCH_INVOKE_MAX_RUN_SECONDS."
    ),
)
@invoke_api_options
@click.option(
    "--worker-id",
    default=None,
    help=(
        "Consumer identity for the queue. Rarely needed: defaults to "
        "'<hostname>-<pid>', already unique across k8s pods, docker-compose "
        "replicas, and multiple bare processes on one host. Override only if "
        "you want a specific, predictable identity (e.g. $(POD_NAME))."
    ),
)
@click.option("--project-root", type=click.Path(exists=True), default=".", help="Project root directory.")
@watch_profile_options
@click.option("--debug/--no-debug", default=False, help="Show DEBUG logging on the console (default: INFO).")
def consume_command(
    queue: str,
    max_concurrent: int,
    dispatch_retry_attempts: int,
    shutdown_timeout: float,
    acks_late: bool,
    max_deliveries: int,
    reclaim_idle_seconds: float,
    completed_ttl_seconds: float,
    hygiene_interval: float,
    prune_run_results: bool | None,
    keep_runs: int | None,
    keep_failed_runs: int | None,
    run_results_max_age_hours: float | None,
    run_results_max_total_mb: float | None,
    reclaim_repos_cache: bool | None,
    run_results_sweep_interval: float | None,
    health_port: int | None,
    serve_api: bool,
    invoke_token_env: str,
    invoke_max_run_seconds: float,
    invoke_max_queue_lag: int,
    invoke_run_ttl_seconds: int,
    insecure_no_invoke_auth: bool,
    worker_id: str | None,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    debug: bool,
) -> None:
    """Start the `watch consume` service."""
    configure_service_logging(debug=debug)

    if acks_late and completed_ttl_seconds <= reclaim_idle_seconds:
        raise click.UsageError(
            "--completed-ttl-seconds must be greater than --reclaim-idle-seconds, or the "
            "duplicate-skip marker can expire before a redelivered job ever checks it."
        )

    if serve_api and health_port is None:
        raise click.UsageError("--serve-api needs --health-port: it is the port the invoke API listens on.")
    invoke_api = (
        build_invoke_api_config(
            invoke_token_env=invoke_token_env,
            insecure_no_invoke_auth=insecure_no_invoke_auth,
            invoke_max_queue_lag=invoke_max_queue_lag,
            invoke_run_ttl_seconds=invoke_run_ttl_seconds,
        )
        if serve_api
        else None
    )

    root = Path(project_root).absolute()

    from abt.project import load_watch_retention
    from abt.watch.builders import build_worker_runner
    from abt.watch.worker import RunRetentionPolicy

    retention = load_watch_retention(root)

    def _pick(cli_value: Any, configured: Any) -> Any:
        return configured if cli_value is None else cli_value

    run_retention = (
        RunRetentionPolicy(
            keep=_pick(keep_runs, retention.keep_runs),
            older_than_days=_pick(run_results_max_age_hours, retention.max_age_hours) / 24.0,
            max_total_bytes=int(_pick(run_results_max_total_mb, retention.max_total_mb) * 1024 * 1024),
            keep_failed=_pick(keep_failed_runs, retention.keep_failed_runs),
            reclaim_repos=_pick(reclaim_repos_cache, retention.reclaim_repos_cache),
            sweep_interval=_pick(run_results_sweep_interval, retention.sweep_interval_seconds),
        )
        if _pick(prune_run_results, retention.prune)
        else None
    )

    run_watch_service(
        "Worker",
        project_root=project_root,
        debug=debug,
        queue_url=queue,
        build_runner=lambda: build_worker_runner(
            root,
            queue,
            max_concurrent=max_concurrent,
            dispatch_retry_attempts=dispatch_retry_attempts,
            shutdown_timeout=shutdown_timeout,
            health_port=health_port,
            worker_id=worker_id,
            acks_late=acks_late,
            max_deliveries=max_deliveries,
            reclaim_idle_seconds=reclaim_idle_seconds,
            completed_ttl_seconds=completed_ttl_seconds,
            hygiene_interval=hygiene_interval,
            run_retention=run_retention,
            profile=profile_selection(target, profiles_dir),
            invoke_api=invoke_api,
            invoke_max_run_seconds=invoke_max_run_seconds,
        ),
    )
