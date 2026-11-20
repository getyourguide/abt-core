"""``databricks_run_get`` tool."""

from __future__ import annotations

from abt.integrations.databricks.jobs import fetch_run_markdown
from abt.integrations.databricks.utils import extract_run_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_run_get(run_id_or_url: str) -> str:
    """Get the state and failure reason of one Databricks job run, with per-task status.

    Use this first when someone shares a failed or slow run (a run URL or run id). It returns the run's
    state, why it ended (termination message and code), every task with its own state and failure
    message, the cluster ids the tasks used, and the run page URL. It does not return logs or the task's
    error text: call databricks_run_output_get with a task_key for that. Pipeline tasks show their pipeline
    id; read their failures with databricks_pipeline_events_list. For the job definition use
    databricks_job_get, and for earlier runs of the same job use databricks_job_runs_list. Runs are
    deleted after 60 days.

    Args:
        run_id_or_url: Numeric run id, or a run URL such as https://<host>/jobs/123/runs/456 (the run id is the number after /runs/).
    """
    if err := blank("run_id_or_url", run_id_or_url, "Pass a run id or a run URL."):
        return err
    return run(lambda: fetch_run_markdown(extract_run_id(run_id_or_url)))
