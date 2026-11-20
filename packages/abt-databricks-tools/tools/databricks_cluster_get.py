"""``databricks_cluster_get`` tool."""

from __future__ import annotations

from abt.integrations.databricks.clusters import fetch_cluster_markdown
from abt.integrations.databricks.utils import extract_cluster_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_cluster_get(cluster_id_or_url: str) -> str:
    """Get a Databricks cluster's state, why it terminated, and its configuration.

    Use this when a run or notebook points at a cluster: the termination code and type (for example a
    cloud failure, an out-of-memory driver or inactivity), the latest state message, the Spark version,
    node types, worker count or autoscale range, and the auto-termination setting. It covers one cluster
    by id; job clusters that exist only for a run are shown by databricks_job_get. To start a stopped
    cluster use databricks_cluster_start.

    Args:
        cluster_id_or_url: Cluster id such as 0123-456789-abcdefgh, or a cluster URL containing /clusters/<id>.
    """
    if err := blank("cluster_id_or_url", cluster_id_or_url, "Pass a cluster id or a cluster URL."):
        return err
    return run(lambda: fetch_cluster_markdown(extract_cluster_id(cluster_id_or_url)))
