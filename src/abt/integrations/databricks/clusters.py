"""Databricks cluster info via databricks-sdk."""

from __future__ import annotations

from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import enum_value


def _autoscale_dict(cluster: Any) -> dict[str, int] | None:
    autoscale = getattr(cluster, "autoscale", None)
    if autoscale is None:
        return None
    min_workers = getattr(autoscale, "min_workers", None)
    max_workers = getattr(autoscale, "max_workers", None)
    if min_workers is None and max_workers is None:
        return None
    return {
        "min_workers": int(min_workers or 0),
        "max_workers": int(max_workers or 0),
    }


def _termination_dict(cluster: Any) -> dict[str, Any] | None:
    reason = getattr(cluster, "termination_reason", None)
    if reason is None:
        return None
    return {
        "code": enum_value(getattr(reason, "code", None)),
        "type": enum_value(getattr(reason, "type", None)),
        "parameters": dict(getattr(reason, "parameters", None) or {}),
    }


def get_cluster_info(cluster_id: str, credentials: dict[str, str] | None = None) -> dict[str, Any]:
    client = get_databricks_client(credentials)

    def _fetch() -> Any:
        return client.clusters.get(cluster_id)

    cluster = call_databricks(f"clusters.get({cluster_id})", _fetch)
    return {
        "cluster_id": cluster.cluster_id,
        "cluster_name": cluster.cluster_name,
        "state": enum_value(cluster.state),
        "state_message": cluster.state_message or None,
        "termination": _termination_dict(cluster),
        "autotermination_minutes": cluster.autotermination_minutes,
        "spark_version": cluster.spark_version,
        "node_type_id": cluster.node_type_id,
        "driver_node_type_id": cluster.driver_node_type_id,
        "num_workers": cluster.num_workers,
        "autoscale": _autoscale_dict(cluster),
        "creator_user_name": cluster.creator_user_name,
    }


def format_cluster_markdown(info: dict[str, Any]) -> str:
    lines = [
        f"# Cluster: {info.get('cluster_name') or info.get('cluster_id')}",
        "",
        f"- **State**: {info.get('state')}",
    ]
    if info.get("state_message"):
        lines.append(f"- **State message**: {info['state_message']}")
    termination = info.get("termination")
    if termination:
        params = ", ".join(f"{k}={v}" for k, v in termination["parameters"].items())
        lines.append(
            f"- **Termination**: {termination['code']} ({termination['type']})" + (f", {params}" if params else "")
        )
    lines.extend([f"- **Spark**: {info.get('spark_version')}", f"- **Node type**: {info.get('node_type_id')}"])
    if info.get("driver_node_type_id"):
        lines.append(f"- **Driver node type**: {info['driver_node_type_id']}")
    if info.get("num_workers") is not None:
        lines.append(f"- **Workers**: {info['num_workers']}")
    autoscale = info.get("autoscale")
    if autoscale:
        lines.append(f"- **Autoscale**: {autoscale['min_workers']}–{autoscale['max_workers']} workers")
    if (minutes := info.get("autotermination_minutes")) is not None:
        lines.append(
            f"- **Auto-terminates after (mins)**: {minutes}" if minutes else "- **Auto-termination**: disabled"
        )
    if info.get("creator_user_name"):
        lines.append(f"- **Creator**: {info['creator_user_name']}")
    return "\n".join(lines)


def fetch_cluster_markdown(cluster_id: str, credentials: dict[str, str] | None = None) -> str:
    """Get cluster config; returns markdown (single choke point for tools and retrievers)."""
    return format_cluster_markdown(get_cluster_info(cluster_id, credentials))


def start_cluster(cluster_id: str, credentials: dict[str, str] | None = None) -> str:
    """Start an interactive cluster."""
    client = get_databricks_client(credentials)
    call_databricks(f"clusters.start({cluster_id})", lambda: client.clusters.start(cluster_id))
    return f"Start requested for cluster `{cluster_id}`."


def terminate_cluster(cluster_id: str, credentials: dict[str, str] | None = None) -> str:
    """Terminate (delete) an interactive cluster."""
    client = get_databricks_client(credentials)
    call_databricks(f"clusters.delete({cluster_id})", lambda: client.clusters.delete(cluster_id))
    return f"Terminate requested for cluster `{cluster_id}`."
