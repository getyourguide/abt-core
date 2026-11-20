"""``databricks_warehouse_list`` tool."""

from __future__ import annotations

from abt.integrations.databricks.warehouses import list_warehouses_markdown
from langchain_core.tools import tool

from ._common import out_of_range, run


@tool(parse_docstring=True)
def databricks_warehouse_list(limit: int = 50) -> str:
    """List the SQL warehouses the credential can see, with id, state and size.

    Use this to find a warehouse_id for databricks_query_execute or to filter databricks_query_history_list.
    A STOPPED warehouse starts automatically when a statement is sent to it, which adds a delay and a cost.
    For one warehouse's configuration use databricks_warehouse_get.

    Args:
        limit: Maximum warehouses to return, 1-500.
    """
    if err := out_of_range("limit", limit, 1, 500):
        return err
    return run(lambda: list_warehouses_markdown(limit=limit))
