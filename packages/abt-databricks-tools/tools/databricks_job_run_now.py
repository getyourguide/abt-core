"""``databricks_job_run_now`` tool."""

from __future__ import annotations

from abt.integrations.databricks.jobs import run_job_now
from abt.integrations.databricks.utils import extract_job_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_job_run_now(job_id_or_url: str) -> str:
    """Start a new run of a Databricks job right now, using the job's default parameters.

    This is a write tool: it starts real compute and may change data or notify people, so call it only
    when the user asked for the run, never to "check" something. It cannot pass parameters. It returns the
    new run id immediately without waiting; follow up with databricks_run_get to see how it is going. It
    needs allow_writes on the jobs component and the credential must be allowed to run the job.

    Args:
        job_id_or_url: Numeric job id, or a job URL such as https://<host>/jobs/123.
    """
    if err := blank("job_id_or_url", job_id_or_url, "Pass a job id or a job URL."):
        return err
    return run(lambda: run_job_now(extract_job_id(job_id_or_url)))
