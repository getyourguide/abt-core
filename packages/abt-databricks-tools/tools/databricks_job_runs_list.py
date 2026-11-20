"""``databricks_job_runs_list`` tool."""

from __future__ import annotations

from abt.integrations.databricks.jobs import fetch_job_runs_markdown
from abt.integrations.databricks.utils import extract_job_id, iso_to_epoch_ms
from langchain_core.tools import tool

from ._common import out_of_range, run


@tool(parse_docstring=True)
def databricks_job_runs_list(
    job_id_or_url: str = "",
    limit: int = 20,
    active_only: bool = False,
    started_after: str = "",
    started_before: str = "",
) -> str:
    """List recent runs of a Databricks job, newest first, with each run's state and failure message.

    Use this to see whether a failure is new or recurring, or what is running right now. Leave
    job_id_or_url empty to list the latest runs across all jobs. Start times are UTC. When more runs exist
    than limit, the output says so; narrow with a job id, active_only or a started_after/started_before
    window rather than raising limit far. Databricks keeps run history for 60 days; for older runs query
    system.lakeflow.job_run_timeline (395 days) with databricks_query_execute. To dig into one run use
    databricks_run_get with its run id.

    Args:
        job_id_or_url: Numeric job id or job URL. Leave empty for runs across all jobs.
        limit: Maximum runs to return, 1-100. Ten to twenty is enough to spot a pattern.
        active_only: When true, return only runs that have not finished.
        started_after: Only runs that started at or after this ISO-8601 time, for example 2026-11-01T00:00:00Z or 2026-11-01 (UTC when no zone is given). Leave empty for no lower bound.
        started_before: Only runs that started at or before this ISO-8601 time. Leave empty for no upper bound.
    """
    if err := out_of_range("limit", limit, 1, 100):
        return err
    raw = job_id_or_url.strip()

    def call() -> str:
        return fetch_job_runs_markdown(
            extract_job_id(raw) if raw else None,
            limit=limit,
            active_only=active_only,
            start_time_from=iso_to_epoch_ms(started_after, name="started_after"),
            start_time_to=iso_to_epoch_ms(started_before, name="started_before"),
        )

    return run(call)
