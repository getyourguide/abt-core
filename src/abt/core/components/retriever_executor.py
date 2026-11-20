"""Parallel retriever execution with the global ``ABT_THREADS`` budget."""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed

from abt.infra.concurrency import cap_by_threads_budget
from abt.log import get_logger

logger = get_logger(__name__)


def run_named_jobs_parallel(
    jobs: Mapping[str, Callable[[], str]],
    *,
    max_workers: int | None = None,
) -> dict[str, str]:
    """Run *jobs* concurrently and return name → result (empty dict when no jobs)."""
    if not jobs:
        return {}
    if max_workers is not None and max_workers <= 0:
        return {name: fn() for name, fn in jobs.items()}
    worker_budget = len(jobs) if max_workers is None else max_workers
    workers = cap_by_threads_budget(worker_budget)
    workers = min(workers, len(jobs))
    if workers <= 1:
        return {name: fn() for name, fn in jobs.items()}

    out: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_to_name = {pool.submit(contextvars.copy_context().run, fn): name for name, fn in jobs.items()}
        for future in as_completed(future_to_name):
            name = future_to_name[future]
            out[name] = future.result()
    logger.debug("retriever_executor completed %d jobs with workers=%d", len(out), workers)
    return out
