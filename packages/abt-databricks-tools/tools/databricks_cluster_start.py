"""``databricks_cluster_start`` tool."""

from __future__ import annotations

from abt.integrations.databricks.clusters import start_cluster
from abt.integrations.databricks.utils import extract_cluster_id
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_cluster_start(cluster_id_or_url: str) -> str:
    """Start a terminated Databricks cluster.

    This is a write tool: a running cluster costs money until it auto-terminates, so call it only when
    the user asked. It returns as soon as the start is requested; the cluster takes a few minutes to
    reach RUNNING, so poll databricks_cluster_get rather than assuming it is ready. It needs
    allow_writes on the compute component.

    Args:
        cluster_id_or_url: Cluster id such as 0123-456789-abcdefgh, or a cluster URL containing /clusters/<id>.
    """
    if err := blank("cluster_id_or_url", cluster_id_or_url, "Pass a cluster id or a cluster URL."):
        return err
    return run(lambda: start_cluster(extract_cluster_id(cluster_id_or_url)))
