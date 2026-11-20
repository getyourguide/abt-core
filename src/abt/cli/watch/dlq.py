"""``abt watch dlq`` — inspect and replay jobs that exhausted ``--max-deliveries`` (``<queue>:dlq``)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, TypeVar

import rich_click as click

from abt.cli._ui import error, info, plain
from abt.cli.watch._service import check_queue_reachable

if TYPE_CHECKING:
    from abt.watch.queue import RedisQueue

_T = TypeVar("_T")

_queue_option = click.option(
    "--queue",
    envvar="ABT_WATCH_QUEUE",
    required=True,
    help="Queue URL, e.g. redis://host:6379. Also reads ABT_WATCH_QUEUE.",
)


def _with_queue(url: str, fn: Callable[[RedisQueue], Awaitable[_T]]) -> _T:
    async def _run() -> _T:
        from abt.watch.queue import RedisQueue

        queue = RedisQueue(url)
        try:
            await check_queue_reachable(queue, url)
            return await fn(queue)
        finally:
            await queue.close()

    return asyncio.run(_run())


@click.group(
    "dlq",
    help=(
        "Inspect and replay dead-lettered jobs: the ones a `consume --acks-late` worker gave up on after "
        "`--max-deliveries`. Requires the 'queue' extra."
    ),
)
def dlq_group() -> None:
    pass


@dlq_group.command("list", help="List dead-lettered jobs, oldest first.")
@_queue_option
@click.option("--limit", type=click.IntRange(min=1), default=50, show_default=True, help="Most entries to show.")
def list_command(queue: str, limit: int) -> None:
    letters = _with_queue(queue, lambda q: q.dead_letters(limit=limit))
    if not letters:
        info("Dead-letter queue is empty.")
        return
    for letter in letters:
        target = letter.wire.get("selector") or letter.wire.get("agent") or "?"
        plain(
            f"{letter.entry_id}  target={target}  deliveries={letter.delivery_count}  "
            f"reason={letter.reason or '?'}  original={letter.original_id or '?'}"
        )
    info(f"{len(letters)} shown. Replay with `abt watch dlq replay --id ID` or `--all`.")


@dlq_group.command(
    "replay",
    help=(
        "Publish dead-lettered jobs back to the dispatch stream with a fresh delivery budget, then remove them "
        "from the dead-letter queue. Invoke-API runs stay parked: their run is already marked failed."
    ),
)
@_queue_option
@click.option("--id", "entry_ids", multiple=True, help="DLQ entry id from `list`. Repeatable.")
@click.option("--all", "replay_all", is_flag=True, help="Replay every entry (oldest first, up to --limit).")
@click.option("--limit", type=click.IntRange(min=1), default=None, help="With --all: replay at most this many.")
def replay_command(queue: str, entry_ids: tuple[str, ...], replay_all: bool, limit: int | None) -> None:
    if bool(entry_ids) == replay_all:
        raise click.UsageError("Pass --id (one or more) or --all.")
    if limit is not None and not replay_all:
        raise click.UsageError("--limit only applies with --all.")
    result = _with_queue(
        queue,
        lambda q: q.replay_dead_letters(entry_ids=list(entry_ids) if entry_ids else None, limit=limit),
    )
    for entry_id in result.replayed:
        plain(f"replayed {entry_id}")
    for entry_id, why in result.skipped.items():
        plain(f"skipped  {entry_id}: {why}")
    info(f"{len(result.replayed)} replayed, {len(result.skipped)} skipped.")
    if entry_ids and result.skipped:
        error("Some requested entries were not replayed.")
        raise click.exceptions.Exit(1)
