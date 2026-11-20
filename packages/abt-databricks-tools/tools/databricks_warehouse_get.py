"""``databricks_warehouse_get`` tool."""

from __future__ import annotations

from abt.integrations.databricks.utils import extract_warehouse_id
from abt.integrations.databricks.warehouses import fetch_warehouse_markdown
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_warehouse_get(warehouse_id_or_url: str) -> str:
    """Get one Databricks SQL warehouse's state, size, scaling range, auto-stop setting and tags.

    Use this when SQL is slow, queued or failing and you suspect warehouse capacity or a stopped
    warehouse; pair it with databricks_query_history_list for the statements that ran on it. Find ids with
    databricks_warehouse_list.

    Args:
        warehouse_id_or_url: Warehouse id (16 hex characters), or a URL containing /sql/warehouses/<id>.
    """
    if err := blank("warehouse_id_or_url", warehouse_id_or_url, "List warehouses with databricks_warehouse_list."):
        return err
    return run(lambda: fetch_warehouse_markdown(extract_warehouse_id(warehouse_id_or_url)))
