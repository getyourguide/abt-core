"""``databricks_cluster_terminate`` tool."""

from __future__ import annotations

from abt.integrations.databricks.clusters import terminate_cluster
from abt.integrations.databricks.utils import extract_cluster_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_cluster_terminate(cluster_id_or_url: str) -> str:
    """Stop a running Databricks cluster. Its configuration is kept and it can be started again.

    This is a write tool: stopping a cluster interrupts every notebook and job running on it, so call it
    only when the user asked and databricks_cluster_get shows nothing they still need is running. It
    returns once the stop is requested. It needs allow_writes on the compute component.

    Args:
        cluster_id_or_url: Cluster id such as 0123-456789-abcdefgh, or a cluster URL containing /clusters/<id>.
    """
    if err := blank("cluster_id_or_url", cluster_id_or_url, "Pass a cluster id or a cluster URL."):
        return err
    return run(lambda: terminate_cluster(extract_cluster_id(cluster_id_or_url)))
