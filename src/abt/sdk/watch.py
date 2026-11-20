"""Public SDK: event-driven workflow watching (programmatic ``abt watch run``).

Mirrors the ``abt watch run``, ``abt watch produce`` and ``abt watch consume`` CLI commands.
The SDK owns no process-level concerns (signal handlers, console logging) —
those belong to the embedding application — so each surface here is just
profile activation plus a configured runner. Construction itself is never
duplicated against the CLI: standalone delegates to
:class:`~abt.watch.runner.WatchRunner` directly (its only caller besides the
CLI), and the distributed pair delegates to the same
:mod:`abt.watch.builders` choke point ``abt.cli.watch.produce``/``abt.cli.watch.consume``
call, so the CLI and SDK can never wire a ``WatchRunner``/``LeaderElectedRunner``/
``WorkerRunner`` differently by accident.

Six entry points, one pair per mode:

- :func:`watch` / :func:`build_watch_runner` — standalone: one process runs
  sources and executes dispatches in-process.
- :func:`triggerer` / :func:`build_triggerer_runner` — distributed trigger
  plane: runs sources, publishes normalized dispatch requests to a queue.
  Safe with replicas > 1 (Redis-backed leader election). Requires the
  ``queue`` extra.
- :func:`worker` / :func:`build_worker_runner` — distributed execution plane:
  competing consumer, executes whatever the triggerer publishes. Requires the
  ``queue`` extra.

Each ``build_*`` function returns a configured runner so the caller can drive
``run()`` / ``stop()`` and read ``health_status()`` themselves; the bare
function is a fire-and-forget coroutine that builds one internally and blocks
until it stops (cancel the awaiting task for graceful shutdown).
"""

from __future__ import annotations

import inspect
import os
import sys
import types
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.log import get_logger
from abt.watch.invoke_config import DEFAULT_MAX_RUN_SECONDS, InvokeApiConfig
from abt.watch.models import DEFAULT_COOLDOWN_SECONDS

if TYPE_CHECKING:
    from abt.watch.leader import LeaderElectedRunner
    from abt.watch.runner import ProfileSelection, WatchRunner
    from abt.watch.worker import RunRetentionPolicy, WorkerRunner

logger = get_logger(__name__)


def __getattr__(name: str) -> Any:
    # RunRetentionPolicy lives in abt.watch.worker, which pulls in the whole worker stack;
    # resolve it on first access so importing this module stays cheap.
    if name == "RunRetentionPolicy":
        from abt.watch.worker import RunRetentionPolicy

        return RunRetentionPolicy
    raise AttributeError(f"module 'abt.sdk.watch' has no attribute {name!r}")


def _resolve_queue_url(queue: str | None) -> str:
    queue_url = queue or os.environ.get("ABT_WATCH_QUEUE")
    if not queue_url:
        raise ValueError("Specify queue=... (or set ABT_WATCH_QUEUE) — a queue URL, e.g. redis://host:6379.")
    return queue_url


def _activate(
    project_root: str | Path,
    *,
    target: str | None,
    profiles_dir: str | Path | None,
    publish_profile_env: bool,
) -> tuple[Path, ProfileSelection]:
    """Activate the project profile; return its absolute root and the profile selection.

    The selection is handed to the runner so its own profile reloads (every reconcile,
    worker startup, trigger credentials) use the same target / publish choice.

    Shared by all three ``build_*`` factories so profile activation can never
    drift between ``abt watch run``/``abt watch produce``/``abt watch consume``'s SDK parity.
    """
    from abt.runtime_context import activate_project
    from abt.watch.runner import ProfileSelection

    activate_project(
        project_root,
        profiles_dir=profiles_dir,
        target=target,
        publish_profile_env=publish_profile_env,
    )
    # ``.absolute()`` matches the CLI (abt.cli.watch/triggerer/worker) — keeps a
    # symlinked root logical so git-sync rotation doesn't pin paths to the
    # startup worktree.
    selection = ProfileSelection(target=target, profiles_dir=profiles_dir, publish_env=publish_profile_env)
    return Path(project_root).absolute(), selection


def build_watch_runner(
    project_root: str | Path = ".",
    *,
    entrypoint_selectors: list[str] | None = None,
    watch_all: bool = False,
    tags: list[str] | None = None,
    max_concurrent: int = 5,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    reconcile_interval: float = 60.0,
    use_partial_parse: bool = False,
    shutdown_timeout: float = 30.0,
    health_port: int | None = None,
    max_reconcile_failures: int = 3,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    publish_profile_env: bool = True,
) -> WatchRunner:
    """Build a :class:`~abt.watch.runner.WatchRunner` with the project profile active.

    Activates the project profile first (like the ``run`` path) so MCP JSON
    ``env_var(...)`` calls resolve during reconcile compiles. Pass
    *entrypoint_selectors*, *tags*, or *watch_all* (mirrors the CLI's positional
    entrypoints / ``--tags`` / ``--all``).
    """
    if not entrypoint_selectors and not watch_all and not tags:
        raise ValueError(
            "Specify entrypoint_selectors=[...], tags=[...], or watch_all=True to watch all triggered entrypoints."
        )

    from abt.watch.runner import WatchRunner

    root, profile = _activate(
        project_root, target=target, profiles_dir=profiles_dir, publish_profile_env=publish_profile_env
    )

    return WatchRunner(
        root,
        entrypoint_selectors=entrypoint_selectors,
        tag_filter=tags,
        max_concurrent=max_concurrent,
        cooldown_seconds=cooldown_seconds,
        reconcile_interval=reconcile_interval,
        use_partial_parse=use_partial_parse,
        shutdown_timeout=shutdown_timeout,
        health_port=health_port,
        max_reconcile_failures=max_reconcile_failures,
        profile=profile,
    )


async def watch(
    project_root: str | Path = ".",
    *,
    entrypoint_selectors: list[str] | None = None,
    watch_all: bool = False,
    tags: list[str] | None = None,
    max_concurrent: int = 5,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    reconcile_interval: float = 60.0,
    use_partial_parse: bool = False,
    shutdown_timeout: float = 30.0,
    health_port: int | None = None,
    max_reconcile_failures: int = 3,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    publish_profile_env: bool = True,
) -> None:
    """Run the watch loop until stopped (programmatic ``abt watch run``).

    Blocks until the underlying :class:`~abt.watch.runner.WatchRunner` stops.
    Cancelling the awaiting task tears the loop down and still drains in-flight
    dispatches (honoring *shutdown_timeout*) via the runner's ``finally`` block.

    For an explicit graceful shutdown — the path the CLI uses on SIGINT/SIGTERM —
    or to read health, use :func:`build_watch_runner` and drive the runner
    yourself: run ``run()`` as a task and call ``await runner.stop()`` to signal it.
    """
    runner = build_watch_runner(
        project_root,
        entrypoint_selectors=entrypoint_selectors,
        watch_all=watch_all,
        tags=tags,
        max_concurrent=max_concurrent,
        cooldown_seconds=cooldown_seconds,
        reconcile_interval=reconcile_interval,
        use_partial_parse=use_partial_parse,
        shutdown_timeout=shutdown_timeout,
        health_port=health_port,
        max_reconcile_failures=max_reconcile_failures,
        target=target,
        profiles_dir=profiles_dir,
        publish_profile_env=publish_profile_env,
    )
    await runner.run()


def build_triggerer_runner(
    project_root: str | Path = ".",
    queue: str | None = None,
    *,
    entrypoint_selectors: list[str] | None = None,
    watch_all: bool = False,
    tags: list[str] | None = None,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    reconcile_interval: float = 60.0,
    use_partial_parse: bool = False,
    health_port: int | None = None,
    max_reconcile_failures: int = 3,
    replica_group: str | None = None,
    lease_seconds: float = 15.0,
    stream_maxlen: int = 10_000,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    publish_profile_env: bool = True,
) -> LeaderElectedRunner:
    """Build a :class:`~abt.watch.leader.LeaderElectedRunner` (programmatic ``abt watch produce``).

    Distributed counterpart of :func:`build_watch_runner`: same trigger plane
    (sources, credentials, filters, vars resolution), but publishes normalized
    dispatch requests to *queue* for ``abt watch consume`` processes to execute
    instead of running them in-process. Safe to run with replicas > 1 —
    Redis-backed leader election elects one active replica; the rest stand by
    (see :mod:`abt.watch.leader`). Requires the ``queue`` extra:
    ``uv pip install 'abt-core[queue] @ git+https://github.com/getyourguide/abt-core.git'``.

    *queue* falls back to the ``ABT_WATCH_QUEUE`` env var, matching
    ``abt watch produce --queue``. Activates the project profile first, like
    :func:`build_watch_runner`. Pass *entrypoint_selectors*, *tags*, or
    *watch_all*.
    """
    # Validate before any side effect (activate_project publishes profile env
    # to os.environ by default) — mirrors build_watch_runner's fail-fast order
    # so a missing selector never leaks a profile's credentials into the
    # process env before raising.
    if not entrypoint_selectors and not watch_all and not tags:
        raise ValueError(
            "Specify entrypoint_selectors=[...], tags=[...], or watch_all=True to trigger all entrypoints."
        )
    queue_url = _resolve_queue_url(queue)

    from abt.watch.builders import build_triggerer_runner as _build_triggerer_runner

    root, profile = _activate(
        project_root, target=target, profiles_dir=profiles_dir, publish_profile_env=publish_profile_env
    )

    return _build_triggerer_runner(
        root,
        queue_url,
        entrypoint_selectors=entrypoint_selectors,
        watch_all=watch_all,
        tag_filter=tags,
        cooldown_seconds=cooldown_seconds,
        reconcile_interval=reconcile_interval,
        use_partial_parse=use_partial_parse,
        health_port=health_port,
        max_reconcile_failures=max_reconcile_failures,
        replica_group=replica_group,
        lease_seconds=lease_seconds,
        stream_maxlen=stream_maxlen,
        profile=profile,
    )


async def triggerer(*args: Any, **kwargs: Any) -> None:
    """Run the triggerer until stopped (programmatic ``abt watch produce``).

    Forwards every argument to :func:`build_triggerer_runner` — see its
    signature for the full parameter list. Blocks until the underlying
    :class:`~abt.watch.leader.LeaderElectedRunner` stops. For an explicit
    graceful shutdown or to read health, call :func:`build_triggerer_runner`
    yourself and drive the runner directly.
    """
    await build_triggerer_runner(*args, **kwargs).run()


def build_worker_runner(
    project_root: str | Path = ".",
    queue: str | None = None,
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
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    publish_profile_env: bool = True,
    invoke_api: InvokeApiConfig | None = None,
    invoke_max_run_seconds: float = DEFAULT_MAX_RUN_SECONDS,
) -> WorkerRunner:
    """Build a :class:`~abt.watch.worker.WorkerRunner` (programmatic ``abt watch consume``).

    Execution-plane counterpart to :func:`build_triggerer_runner`: a pure
    competing consumer over *queue* — no reconcile loop, no event sources, no
    selectors. Run any number of these; sharding lives entirely on the
    trigger plane. Requires the ``queue`` extra:
    ``uv pip install 'abt-core[queue] @ git+https://github.com/getyourguide/abt-core.git'``.

    *queue* falls back to the ``ABT_WATCH_QUEUE`` env var, matching
    ``abt watch consume --queue``. Activates the project profile first (published
    once at startup — workers have no reconcile loop to re-publish it).

    *acks_late*/*max_deliveries*/*reclaim_idle_seconds*/*completed_ttl_seconds*/*hygiene_interval*
    mirror ``abt watch consume``'s flags of the same name. The former two enforce the same
    invariant -- *completed_ttl_seconds* must outlive *reclaim_idle_seconds*
    when *acks_late* is set -- but :class:`~abt.watch.queue.RedisQueue` raises
    a bare ``ValueError`` here, not the CLI's friendlier ``click.UsageError``.
    *run_retention* mirrors its ``--keep-runs``/``--run-results-max-age-hours``/
    ``--run-results-max-total-mb`` flags, but defaults to ``None`` (no pruning) rather
    than the CLI's opinionated defaults — an embedder that never asked for pruning
    should not silently get it. Pass a :class:`RunRetentionPolicy`
    to enable it.

    *invoke_api* mirrors ``--serve-api`` and its flags: the worker also serves the agent invoke API on
    *health_port* (required), enqueueing runs for the whole fleet. Needs the ``serve`` extra. Unlike the CLI,
    its token is passed in directly (``InvokeApiConfig(token=...)``), not read from an env var.
    *invoke_max_run_seconds* caps one invoked run's wall-clock time (``--invoke-max-run-seconds``).
    """
    queue_url = _resolve_queue_url(queue)

    from abt.watch.builders import build_worker_runner as _build_worker_runner

    root, profile = _activate(
        project_root, target=target, profiles_dir=profiles_dir, publish_profile_env=publish_profile_env
    )

    return _build_worker_runner(
        root,
        queue_url,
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
        profile=profile,
        invoke_api=invoke_api,
        invoke_max_run_seconds=invoke_max_run_seconds,
    )


async def worker(*args: Any, **kwargs: Any) -> None:
    """Run the worker until stopped (programmatic ``abt watch consume``).

    Forwards every argument to :func:`build_worker_runner` — see its
    signature for the full parameter list. Blocks until the underlying
    :class:`~abt.watch.worker.WorkerRunner` stops. For an explicit graceful
    shutdown or to read health, call :func:`build_worker_runner` yourself and
    drive the runner directly.
    """
    await build_worker_runner(*args, **kwargs).run()


__all__ = [
    "InvokeApiConfig",
    "RunRetentionPolicy",
    "build_triggerer_runner",
    "build_watch_runner",
    "build_worker_runner",
    "triggerer",
    "watch",
    "worker",
]


class _CallableModule(types.ModuleType):
    """Lets ``abt.sdk.watch`` be both this module and the documented ``sdk.watch(...)`` entry point.

    Importing a submodule rebinds the package attribute to the module, so once ``abt.sdk.watch`` has been
    imported (``from abt.sdk.watch import worker``) ``sdk.watch`` can no longer be the function. Making the
    module itself callable keeps ``sdk.watch(...)`` and ``from abt.sdk.watch import ...`` both valid in any order.
    """

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return watch(*args, **kwargs)


_this_module = sys.modules[__name__]
_this_module.__class__ = _CallableModule
# ``inspect`` and ``unittest.mock`` read these off the object, so ``sdk.watch`` introspects like the coroutine
# function it forwards to: its signature, and an AsyncMock when patched.
_this_module.__signature__ = inspect.signature(watch)  # type: ignore[attr-defined]
inspect.markcoroutinefunction(_this_module)  # type: ignore[type-var]
