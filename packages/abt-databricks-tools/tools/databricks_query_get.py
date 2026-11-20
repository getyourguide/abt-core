"""``databricks_query_get`` tool."""

from __future__ import annotations

from abt.integrations.databricks.queries import fetch_saved_query_markdown
from abt.integrations.databricks.utils import extract_query_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_query_get(query_id: str) -> str:
    """Get a saved Databricks SQL query definition: name, SQL text, warehouse, owner and tags.

    Use this when a dashboard, alert or person refers to a saved query (a /sql/queries/<id> URL). It
    returns the definition, not any results. For statements that actually ran, including failures, use
    databricks_query_history_list; to run SQL yourself use databricks_query_execute.

    Args:
        query_id: Saved query id (a UUID), or a URL containing /sql/queries/<id>.
    """
    if err := blank("query_id", query_id, "Pass a saved query id or a /sql/queries/ URL."):
        return err
    return run(lambda: fetch_saved_query_markdown(extract_query_id(query_id)))
