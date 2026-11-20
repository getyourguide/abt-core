"""CLI command: abt watch run — combined single-process event-driven trigger dispatch.

Monitors trigger sources and dispatches matching entrypoint workflows in the same process.
For the distributed producer/consumer split, see ``abt watch produce`` /
``abt watch consume``. For introspection only, see ``abt watch list``.
"""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

import click

from abt.cli.watch._service import (
    configure_service_logging,
    profile_selection,
    require_known_entrypoints,
    watch_profile_options,
)
from abt.infra.cli_logging import (
    cli_file_log_capture,
    resolve_workspace_base,
)
from abt.log import get_logger
from abt.watch.models import DEFAULT_COOLDOWN_SECONDS

logger = get_logger(__name__)


@click.command(
    "run",
    help="Watch for events and auto-dispatch entrypoint workflows in this process.\n\nMonitors configured trigger sources (Slack, etc.) and dispatches a workflow when its trigger's event matches. Stays alive until SIGINT/SIGTERM. The combined single-process mode — for the distributed split, see `abt watch produce` / `abt watch consume`.",
)
@click.argument("entrypoints", nargs=-1)
@click.option(
    "--all", "watch_all", is_flag=True, default=False, help="Watch every entrypoint workflow with a trigger: ref."
)
@click.option("--max-concurrent", type=int, default=5, help="Max parallel workflow dispatches.")
@click.option(
    "--dispatch-retry-attempts",
    type=click.IntRange(min=1),
    default=3,
    envvar="ABT_WATCH_DISPATCH_RETRY_ATTEMPTS",
    help="Attempts per dispatch on transient integration errors (exponential backoff). Also reads ABT_WATCH_DISPATCH_RETRY_ATTEMPTS.",
)
@click.option(
    "--cooldown",
    type=float,
    default=DEFAULT_COOLDOWN_SECONDS,
    help="Seconds to ignore duplicate events per thread.",
)
@click.option("--reconcile-interval", type=float, default=60.0, help="Seconds between manifest reconciliation checks.")
@click.option(
    "--partial-parse/--no-partial-parse",
    default=False,
    help="Use partial_parse cache during reconcile (faster but may miss changes).",
)
@click.option(
    "--tags", "-t", multiple=True, help="Only watch entrypoint workflows carrying all of these tags (e.g. team:infra)."
)
@click.option(
    "--shutdown-timeout", type=float, default=30.0, help="Seconds to wait for in-flight dispatches on shutdown."
)
@click.option(
    "--health-port",
    type=int,
    default=None,
    help="Port for the health endpoint (K8s probes).",
)
@click.option(
    "--max-reconcile-failures",
    type=click.IntRange(min=1),
    default=3,
    help="Consecutive reconcile failures before liveness flips unhealthy (default 3).",
)
@click.option("--project-root", type=click.Path(exists=True), default=".", help="Project root directory.")
@watch_profile_options
@click.option("--debug/--no-debug", default=False, help="Show DEBUG logging on the console (default: INFO).")
def run_command(
    entrypoints: tuple[str, ...],
    watch_all: bool,
    max_concurrent: int,
    dispatch_retry_attempts: int,
    cooldown: float,
    reconcile_interval: float,
    partial_parse: bool,
    tags: tuple[str, ...],
    shutdown_timeout: float,
    health_port: int | None,
    max_reconcile_failures: int,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    debug: bool,
) -> None:
    """Start the watch service."""
    if not entrypoints and not watch_all and not tags:
        raise click.UsageError(
            "Specify entrypoint workflow name(s), --tags to watch by tag, or --all to watch every triggered entrypoint."
        )

    configure_service_logging(debug=debug)

    root = Path(project_root).absolute()
    require_known_entrypoints(root, entrypoints)
    entrypoint_list = list(entrypoints) if entrypoints else None
    tag_filter = list(tags) if tags else None

    from abt.watch.runner import WatchRunner

    workspace_base = resolve_workspace_base(project_root, None)
    with cli_file_log_capture(workspace_base, debug=debug):
        runner = WatchRunner(
            root,
            entrypoint_selectors=entrypoint_list,
            tag_filter=tag_filter,
            max_concurrent=max_concurrent,
            dispatch_retry_attempts=dispatch_retry_attempts,
            cooldown_seconds=cooldown,
            reconcile_interval=reconcile_interval,
            use_partial_parse=partial_parse,
            shutdown_timeout=shutdown_timeout,
            health_port=health_port,
            max_reconcile_failures=max_reconcile_failures,
            profile=profile_selection(target, profiles_dir),
        )

        loop = asyncio.new_event_loop()

        shutting_down = False

        def _shutdown(sig: int, frame: object) -> None:
            nonlocal shutting_down
            if shutting_down:
                # Second signal: graceful shutdown is taking too long (or wedged).
                # Force-exit rather than swallow the signal and hang the terminal.
                logger.warning("Watch: second %s — forcing exit.", signal.Signals(sig).name)
                os._exit(130)
            shutting_down = True
            logger.info("Watch: received signal %s, shutting down... (press again to force)", signal.Signals(sig).name)
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(runner.stop()))

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        try:
            loop.run_until_complete(runner.run())
        finally:
            loop.close()
