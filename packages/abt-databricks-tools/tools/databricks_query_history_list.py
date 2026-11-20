"""``databricks_query_history_list`` tool."""

from __future__ import annotations

from typing import Literal

from abt.integrations.databricks.queries import query_history_markdown
from abt.integrations.databricks.utils import iso_to_epoch_ms
from langchain_core.tools import tool

from ._common import out_of_range, run


@tool(parse_docstring=True)
def databricks_query_history_list(
    query_id_or_url: str = "",
    warehouse_id: str = "",
    status: Literal["FAILED", "CANCELED", "FINISHED", "RUNNING", "QUEUED"] | None = None,
    hours_back: int = 24,
    limit: int = 25,
    started_before: str = "",
) -> str:
    """List recent SQL statements run on Databricks SQL warehouses, or fetch one execution by id.

    This is the execution log: who ran which SQL, on which warehouse, how long it took, whether it
    failed and the error. Pass query_id_or_url (a /sql/history?queryId=... URL or the id) to read one
    execution in detail: its SQL (up to 30,000 characters, with a note when cut), the error, Spark UI
    link and rows produced; the other filters are ignored then. Otherwise list newest first, filtered by
    warehouse, status and time window; list mode shows only the first 500 characters of each statement.
    One listing covers at most 30 days; to look further back set started_before and the window ends there.
    This is not the saved-query catalogue, which is databricks_query_get.

    Args:
        query_id_or_url: Statement id or a /sql/history?queryId=<id> URL. Leave empty to list.
        warehouse_id: Only statements that ran on this warehouse (id from databricks_warehouse_list). List mode only.
        status: Only statements in this state. Use FAILED to find errors. List mode only.
        hours_back: Window length in hours, 1-720 (30 days), counted back from now or from started_before. List mode only.
        limit: Maximum statements to return, 1-100. List mode only.
        started_before: ISO-8601 time at which the window ends, for example 2026-10-15T00:00:00Z. Leave empty for now. List mode only.
    """
    if err := out_of_range("hours_back", hours_back, 1, 720) or out_of_range("limit", limit, 1, 100):
        return err

    def call() -> str:
        return query_history_markdown(
            query_id_or_url=query_id_or_url.strip() or None,
            warehouse_id=warehouse_id.strip() or None,
            status=status,
            hours_back=hours_back,
            limit=limit,
            end_time_ms=iso_to_epoch_ms(started_before, name="started_before"),
        )

    return run(call)
