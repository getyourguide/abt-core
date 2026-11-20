"""Shared plumbing for the `abt watch` service commands (`run`, `produce`, `consume`)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from abt.infra.cli_logging import cli_file_log_capture, configure_cli_logging, resolve_workspace_base
from abt.log import get_logger

logger = get_logger(__name__)


def watch_profile_options[F: Callable[..., object]](func: F) -> F:
    """``--target`` / ``--profiles-dir``: which profiles.yaml target the service reloads."""
    from abt.cli._options import PROFILES_DIR_OPTION_HELP, TARGET_OPTION_HELP

    func = click.option("--profiles-dir", default=None, help=PROFILES_DIR_OPTION_HELP)(func)
    func = click.option("--target", default=None, envvar="ABT_TARGET", help=TARGET_OPTION_HELP)(func)
    return func


def invoke_api_options[F: Callable[..., object]](func: F) -> F:
    """The invoke API's auth and limit flags, shared by every command that serves it."""
    func = click.option(
        "--insecure-no-invoke-auth",
        is_flag=True,
        default=False,
        help="Serve the invoke API without a bearer token: any caller that can reach the port can run public agents.",
    )(func)
    func = click.option(
        "--invoke-run-ttl-seconds",
        type=click.IntRange(min=1),
        envvar="ABT_WATCH_INVOKE_RUN_TTL_SECONDS",
        default=86400,
        show_default=True,
        help=(
            "How long a run (result included) stays pollable after it last changed state. Run records live in Redis "
            "memory for this long, so size it against your request rate and result sizes. Also reads "
            "ABT_WATCH_INVOKE_RUN_TTL_SECONDS."
        ),
    )(func)
    func = click.option(
        "--invoke-max-queue-lag",
        type=click.IntRange(min=1),
        envvar="ABT_WATCH_INVOKE_MAX_QUEUE_LAG",
        default=1000,
        show_default=True,
        help=(
            "The invoke API answers 429 while this many entries wait unread on the dispatch stream. Size it to what "
            "your workers can drain in a few minutes: past the stream's --stream-maxlen, unread entries (other "
            "callers' runs and trigger jobs) are dropped. Also reads ABT_WATCH_INVOKE_MAX_QUEUE_LAG."
        ),
    )(func)
    func = click.option(
        "--invoke-token-env",
        default="ABT_INVOKE_TOKEN",
        show_default=True,
        help="Env var holding the bearer token the invoke API requires.",
    )(func)
    return func


def build_invoke_api_config(
    *,
    invoke_token_env: str,
    insecure_no_invoke_auth: bool,
    invoke_max_queue_lag: int,
    invoke_run_ttl_seconds: int,
) -> Any:
    """The :class:`~abt.watch.invoke_config.InvokeApiConfig` for the shared flags; refuses to continue without a
    bearer token unless that is explicitly waived."""
    from abt.watch.invoke_config import InvokeApiConfig

    token = os.environ.get(invoke_token_env, "").strip() or None
    if token is None:
        if not insecure_no_invoke_auth:
            raise click.UsageError(
                f"The invoke API requires a bearer token in ${invoke_token_env} "
                "(or pass --insecure-no-invoke-auth to serve it unauthenticated)."
            )
        logger.warning("The invoke API is served with --insecure-no-invoke-auth: it accepts UNAUTHENTICATED requests.")
    return InvokeApiConfig(
        token=token,
        allow_unauthenticated=insecure_no_invoke_auth,
        max_queue_lag=invoke_max_queue_lag,
        run_ttl_seconds=invoke_run_ttl_seconds,
    )


def require_known_entrypoints(project_root: Path, names: tuple[str, ...]) -> None:
    """Reject a named entrypoint that no ``trigger:`` binds, so a typo is a usage error instead of a watcher
    that starts with zero sources and never fires.

    Discovery is parse-only, like ``abt watch list``. If it fails the check is skipped: the runner reports that
    failure on its own, and a broken file must not masquerade as "unknown entrypoint".
    """
    if not names:
        return
    from abt.project import ProjectContext
    from abt.workflows import discover_workflows_dir

    ctx = ProjectContext.from_root(project_root)
    try:
        workflows = discover_workflows_dir(ctx.workflows_dir, project_root=project_root, project_name=project_root.name)
    except Exception:
        logger.debug("Skipping entrypoint name check: discovery failed", exc_info=True)
        return

    bound = {name: workflow.trigger is not None for name, workflow in workflows.items()}
    triggered = sorted(name for name, has_trigger in bound.items() if has_trigger)
    problems = [
        f"{name!r} has no `trigger:`" if name in workflows else f"{name!r} is not a workflow"
        for name in names
        if not bound.get(name)
    ]
    if problems:
        raise click.UsageError(
            f"Cannot watch: {'; '.join(problems)}. Workflows with a trigger: {', '.join(triggered) or '(none)'}."
        )


def profile_selection(target: str | None, profiles_dir: str | None) -> Any:
    """The :class:`~abt.watch.runner.ProfileSelection` for the CLI's ``--target`` / ``--profiles-dir``."""
    from abt.watch.runner import ProfileSelection

    return ProfileSelection(target=target, profiles_dir=profiles_dir)


def configure_service_logging(*, debug: bool) -> None:
    """Foreground long-running service: INFO on the console by default.

    ``--debug`` forces DEBUG; ``ABT_LOG_LEVEL`` overrides the flag default.
    """
    level_name = os.environ.get("ABT_LOG_LEVEL", "").strip().upper()
    console_level = logging.getLevelNamesMapping().get(level_name) if level_name else None
    if console_level is None:
        console_level = logging.DEBUG if debug else logging.INFO
    configure_cli_logging(debug=debug, final_response=False, console_level=console_level)


async def check_queue_reachable(queue: Any, url: str) -> None:
    """Ping the queue at startup so a bad URL/unreachable Redis fails loud, not silently."""
    try:
        await queue.ping()
    except Exception as exc:
        raise click.UsageError(
            f"Cannot reach queue at {url}: {exc}\n"
            "Distributed watch mode requires a running Redis 7+ (or Valkey) server.\n"
            "For local testing: docker run -p 6379:6379 redis:7"
        ) from exc


def make_shutdown_handler(name: str, loop: asyncio.AbstractEventLoop, stop: Any) -> Any:
    """SIGINT/SIGTERM handler: graceful stop on first signal, force-exit on the second."""
    shutting_down = False

    def _shutdown(sig: int, frame: object) -> None:
        nonlocal shutting_down
        if shutting_down:
            # Second signal: graceful shutdown is taking too long (or wedged).
            # Force-exit rather than swallow the signal and hang the terminal.
            logger.warning("%s: second %s — forcing exit.", name, signal.Signals(sig).name)
            os._exit(130)
        shutting_down = True
        logger.info("%s: received signal %s, shutting down... (press again to force)", name, signal.Signals(sig).name)
        # loop.create_task(), not asyncio.ensure_future(): explicitly binds the
        # task to this loop instead of relying on asyncio's default-loop
        # resolution, which is unambiguous here anyway (signal handlers don't
        # run inside a coroutine context) but not worth leaving implicit.
        loop.call_soon_threadsafe(lambda: loop.create_task(stop()))

    return _shutdown


def run_watch_service(
    name: str,
    *,
    project_root: str,
    debug: bool,
    queue_url: str,
    build_runner: Callable[[], Any],
) -> None:
    """Shared foreground-service loop for `abt watch produce` and `abt watch consume`.

    Both commands are otherwise identical shells around a different runner:
    build it, connectivity-check its queue, wire signal handling, run until
    stopped, close the queue. Queue-agnostic: it only relies on ``runner.queue``
    (present on both ``LeaderElectedRunner`` and ``WorkerRunner``), so it never
    needs to know which queue backend a runner was built with.
    """
    from abt.exceptions import RuntimeExecutionError
    from abt.watch.queue import QueueExtraMissingError

    workspace_base = resolve_workspace_base(project_root, None)
    with cli_file_log_capture(workspace_base, debug=debug):
        loop = asyncio.new_event_loop()
        try:
            runner = build_runner()
        except BaseException as exc:
            loop.close()
            if isinstance(exc, QueueExtraMissingError):
                raise RuntimeExecutionError(str(exc), exit_code=2) from exc
            raise
        loop.run_until_complete(check_queue_reachable(runner.queue, queue_url))

        handler = make_shutdown_handler(name, loop, runner.stop)
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

        try:
            loop.run_until_complete(runner.run())
        finally:
            loop.run_until_complete(runner.queue.close())
            loop.close()
