"""``databricks_run_cancel`` tool."""

from __future__ import annotations

from abt.integrations.databricks.jobs import cancel_run
from abt.integrations.databricks.utils import extract_run_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_run_cancel(run_id_or_url: str) -> str:
    """Cancel one in-progress Databricks job run.

    This is a write tool: cancelling stops running tasks, which can leave partial output behind. Call it
    only when the user asked for the cancel. The request is asynchronous, so the run may take a moment to
    reach a terminal state; check with databricks_run_get. It needs allow_writes on the jobs component.

    Args:
        run_id_or_url: Numeric run id, or a run URL such as https://<host>/jobs/123/runs/456.
    """
    if err := blank("run_id_or_url", run_id_or_url, "Pass a run id or a run URL."):
        return err
    return run(lambda: cancel_run(extract_run_id(run_id_or_url)))
