"""Databricks SQL warehouse info via databricks-sdk."""

from __future__ import annotations

from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import clamp_limit, enum_value, more_results_line, take_page


def _tags_dict(tags: Any) -> dict[str, str]:
    if tags is None:
        return {}
    custom = getattr(tags, "custom_tags", None) or []
    return {pair.key: pair.value for pair in custom if getattr(pair, "key", None)}


def get_warehouse_info(warehouse_id: str, credentials: dict[str, str] | None = None) -> dict[str, Any]:
    client = get_databricks_client(credentials)
    wh = call_databricks(f"warehouses.get({warehouse_id})", lambda: client.warehouses.get(id=warehouse_id))
    return {
        "id": wh.id,
        "name": wh.name,
        "state": enum_value(wh.state),
        "cluster_size": wh.cluster_size,
        "min_num_clusters": wh.min_num_clusters,
        "max_num_clusters": wh.max_num_clusters,
        "auto_stop_mins": wh.auto_stop_mins,
        "warehouse_type": enum_value(wh.warehouse_type),
        "enable_serverless_compute": wh.enable_serverless_compute,
        "creator_name": wh.creator_name,
        "tags": _tags_dict(wh.tags),
    }


def format_warehouse_markdown(info: dict[str, Any]) -> str:
    lines = [
        f"# SQL Warehouse: {info.get('name') or info.get('id')}",
        "",
        f"- **ID**: {info.get('id')}",
        f"- **State**: {info.get('state')}",
        f"- **Size**: {info.get('cluster_size')}",
        f"- **Clusters**: {info.get('min_num_clusters')}–{info.get('max_num_clusters')}",
        f"- **Auto-stop (mins)**: {info.get('auto_stop_mins')}",
    ]
    if info.get("warehouse_type"):
        lines.append(f"- **Type**: {info['warehouse_type']}")
    if info.get("enable_serverless_compute") is not None:
        lines.append(f"- **Serverless**: {info['enable_serverless_compute']}")
    if info.get("creator_name"):
        lines.append(f"- **Creator**: {info['creator_name']}")
    tags = info.get("tags") or {}
    if tags:
        tag_str = ", ".join(f"{k}={v}" for k, v in tags.items())
        lines.append(f"- **Tags**: {tag_str}")
    return "\n".join(lines)


def list_warehouses(*, limit: int = 50, credentials: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], bool]:
    client = get_databricks_client(credentials)
    cap = clamp_limit(limit, default=50, maximum=500)
    warehouses, more = call_databricks("warehouses.list", lambda: take_page(client.warehouses.list(), cap))
    items: list[dict[str, Any]] = []
    for wh in warehouses:
        items.append(
            {
                "id": wh.id,
                "name": wh.name,
                "state": enum_value(wh.state),
                "cluster_size": wh.cluster_size,
            }
        )
    return items, more


def format_warehouse_list_markdown(items: list[dict[str, Any]], *, more: bool = False) -> str:
    if not items:
        return "No SQL warehouses found."
    lines = ["# SQL Warehouses", ""]
    for wh in items:
        lines.append(
            f"- **{wh.get('name')}** (`{wh.get('id')}`): state={wh.get('state')}, size={wh.get('cluster_size')}"
        )
    text = "\n".join(lines)
    return text + more_results_line(len(items)) if more else text


def fetch_warehouse_markdown(warehouse_id: str, credentials: dict[str, str] | None = None) -> str:
    """Get SQL warehouse config; returns markdown (single choke point for tools and retrievers)."""
    return format_warehouse_markdown(get_warehouse_info(warehouse_id, credentials))


def list_warehouses_markdown(*, limit: int = 50, credentials: dict[str, str] | None = None) -> str:
    """List SQL warehouses; returns markdown (single choke point for tools and retrievers)."""
    items, more = list_warehouses(limit=limit, credentials=credentials)
    return format_warehouse_list_markdown(items, more=more)
