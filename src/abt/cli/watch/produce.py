"""CLI command: abt watch produce — runs event sources, publishes normalized dispatch requests."""

from __future__ import annotations

from pathlib import Path

import click

from abt.cli.watch._service import (
    configure_service_logging,
    profile_selection,
    require_known_entrypoints,
    run_watch_service,
    watch_profile_options,
)
from abt.watch.models import DEFAULT_COOLDOWN_SECONDS


@click.command(
    "produce",
    help=(
        "Run event sources for selected entrypoint workflows and publish normalized dispatch "
        "requests to a queue for `abt watch consume` processes to execute.\n\n"
        "This is the distributed counterpart of `abt watch run`: same trigger plane "
        "(sources, credentials, filters, vars resolution), but it never dispatches "
        "a workflow itself. Requires the 'queue' extra: uv pip install 'abt-core[queue] @ git+https://github.com/getyourguide/abt-core.git'."
    ),
)
@click.argument("entrypoints", nargs=-1)
@click.option(
    "--all", "watch_all", is_flag=True, default=False, help="Trigger every entrypoint workflow with a trigger: ref."
)
@click.option("--tags", "-t", multiple=True, help="Only trigger entrypoints matching these tags (e.g. team:infra).")
@click.option(
    "--queue",
    envvar="ABT_WATCH_QUEUE",
    required=True,
    help="Queue URL, e.g. redis://host:6379. Also reads ABT_WATCH_QUEUE.",
)
@click.option(
    "--cooldown",
    type=float,
    default=DEFAULT_COOLDOWN_SECONDS,
    help="Seconds to suppress duplicate events per thread. Dedup happens here, before publish.",
)
@click.option("--reconcile-interval", type=float, default=60.0, help="Seconds between manifest reconciliation checks.")
@click.option(
    "--partial-parse/--no-partial-parse",
    default=False,
    help="Use partial_parse cache during reconcile (faster but may miss changes).",
)
@click.option("--health-port", type=int, default=None, help="Port for the health endpoint (K8s probes).")
@click.option(
    "--max-reconcile-failures",
    type=click.IntRange(min=1),
    default=3,
    help="Consecutive reconcile failures before liveness flips unhealthy (default 3).",
)
@click.option(
    "--replica-group",
    default=None,
    help=(
        "Lease key for leader election. Defaults to a name derived from the entrypoint "
        "names/--tags/--all, so unrelated `watch produce` fleets never contend for the same "
        "lease. Override only if you need multiple independent leases for the exact same "
        "trigger selection."
    ),
)
@click.option(
    "--lease-seconds",
    type=float,
    default=15.0,
    help="Leadership lease duration. Only one replica: N pods run sources at a time; others stand by.",
)
@click.option(
    "--stream-maxlen",
    type=click.IntRange(min=1),
    default=10_000,
    help="Approximate cap on the dispatch stream. Bigger survives longer worker "
    "downtime before trimming undelivered entries, at the cost of Redis memory.",
)
@click.option("--project-root", type=click.Path(exists=True), default=".", help="Project root directory.")
@watch_profile_options
@click.option("--debug/--no-debug", default=False, help="Show DEBUG logging on the console (default: INFO).")
def produce_command(
    entrypoints: tuple[str, ...],
    watch_all: bool,
    tags: tuple[str, ...],
    queue: str,
    cooldown: float,
    reconcile_interval: float,
    partial_parse: bool,
    health_port: int | None,
    max_reconcile_failures: int,
    replica_group: str | None,
    lease_seconds: float,
    stream_maxlen: int,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    debug: bool,
) -> None:
    """Start the `watch produce` service."""
    if not entrypoints and not watch_all and not tags:
        raise click.UsageError(
            "Specify entrypoint workflow name(s), --tags to trigger by tag, or --all to trigger every "
            "entrypoint with a trigger: ref."
        )

    configure_service_logging(debug=debug)

    root = Path(project_root).absolute()
    require_known_entrypoints(root, entrypoints)
    entrypoint_list = list(entrypoints) if entrypoints else None
    tag_filter = list(tags) if tags else None

    from abt.watch.builders import build_triggerer_runner

    run_watch_service(
        "Triggerer",
        project_root=project_root,
        debug=debug,
        queue_url=queue,
        build_runner=lambda: build_triggerer_runner(
            root,
            queue,
            entrypoint_selectors=entrypoint_list,
            watch_all=watch_all,
            tag_filter=tag_filter,
            cooldown_seconds=cooldown,
            reconcile_interval=reconcile_interval,
            use_partial_parse=partial_parse,
            health_port=health_port,
            max_reconcile_failures=max_reconcile_failures,
            replica_group=replica_group,
            lease_seconds=lease_seconds,
            stream_maxlen=stream_maxlen,
            profile=profile_selection(target, profiles_dir),
        ),
    )
