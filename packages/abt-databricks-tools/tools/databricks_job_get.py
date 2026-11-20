"""``databricks_job_get`` tool."""

from __future__ import annotations

from abt.integrations.databricks.jobs import fetch_job_markdown
from abt.integrations.databricks.utils import extract_job_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_job_get(job_id_or_url: str) -> str:
    """Get a Databricks job (workflow) definition: tasks and their dependencies, schedule, parameters and clusters.

    Use this to learn what a job runs: each task's notebook path, SQL snippet, pipeline id and cluster,
    the job clusters' Spark version and node types, the cron schedule, default parameters and who the job
    runs as. Read a task's notebook source with databricks_notebook_get using the path shown here instead
    of guessing paths. This describes the definition only; for what happened in a particular execution
    use databricks_run_get, and for a job's history use databricks_job_runs_list.

    Args:
        job_id_or_url: Numeric job id, or a job URL such as https://<host>/jobs/123.
    """
    if err := blank("job_id_or_url", job_id_or_url, "Pass a job id or a job URL."):
        return err
    return run(lambda: fetch_job_markdown(extract_job_id(job_id_or_url)))
