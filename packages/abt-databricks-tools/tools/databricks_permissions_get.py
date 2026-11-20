"""``databricks_permissions_get`` tool."""

from __future__ import annotations

from typing import Literal

from abt.integrations.databricks.permissions import get_permissions_markdown
from langchain_core.tools import tool

from ._common import blank, run


@tool(parse_docstring=True)
def databricks_permissions_get(
    resource_type: Literal[
        "alerts",
        "clusters",
        "cluster-policies",
        "dashboards",
        "dbsql-dashboards",
        "directories",
        "experiments",
        "files",
        "genie",
        "instance-pools",
        "jobs",
        "notebooks",
        "pipelines",
        "queries",
        "registered-models",
        "repos",
        "serving-endpoints",
        "vector-search-endpoints",
        "warehouses",
    ],
    resource_id: str,
) -> str:
    """Get the access control list of a Databricks resource: who has which permission level.

    Use this to confirm who can manage, run or read a job, cluster, warehouse, notebook and so on, for
    example before answering an access question or deciding whether a 403 is expected. It reports ACL
    entries only; it does not grant or change anything. Unity Catalog table grants are not covered:
    read those with databricks_query_execute and SHOW GRANTS. The id format depends on the type: jobs,
    clusters and warehouses use the ids from their own URLs, while notebooks, directories and files use
    the numeric object id.

    Args:
        resource_type: Kind of resource. Note the spelling: warehouses (not sql_warehouses), registered-models and serving-endpoints use hyphens.
        resource_id: Id of the resource, as described above.
    """
    if err := blank("resource_id", resource_id, "Pass the id of the resource."):
        return err
    return run(lambda: get_permissions_markdown(resource_type, resource_id))
