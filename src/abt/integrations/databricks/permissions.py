"""Databricks permissions inspection via SDK."""

from __future__ import annotations

from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import enum_value

# request_object_type values the Permissions API accepts for the resources abt agents inspect, as listed in
# the API reference. The API spells them with hyphens ("registered-models") and rejects the underscore forms.
_VALID_OBJECT_TYPES = frozenset(
    {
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
    }
)


def _permission_levels(entry: Any) -> str:
    levels = []
    for permission in getattr(entry, "all_permissions", None) or []:
        level = enum_value(getattr(permission, "permission_level", None)) or "unknown"
        if getattr(permission, "inherited", False) is True:
            source = ", ".join(getattr(permission, "inherited_from_object", None) or [])
            level += f" (inherited from {source})" if source else " (inherited)"
        levels.append(level)
    return ", ".join(levels) or "unknown"


def _format_acl_entry(entry: Any) -> str:
    principal = (
        getattr(entry, "user_name", None)
        or getattr(entry, "group_name", None)
        or getattr(entry, "service_principal_name", None)
    )
    display = getattr(entry, "display_name", None)
    label = f"{display} ({principal})" if display and principal and display != principal else (principal or display)
    return f"- **{label or 'unknown'}**: {_permission_levels(entry)}"


def format_permissions_markdown(
    *,
    resource_type: str,
    resource_id: str,
    acl: Any,
) -> str:
    lines = [
        f"# Permissions: {resource_type}/{resource_id}",
        "",
    ]
    entries = getattr(acl, "access_control_list", None) or []
    if not entries:
        lines.append("(no ACL entries returned)")
        return "\n".join(lines)
    lines.append("## Access control")
    for entry in entries:
        lines.append(_format_acl_entry(entry))
    return "\n".join(lines)


def get_permissions_markdown(
    resource_type: str,
    resource_id: str,
    *,
    credentials: dict[str, str] | None = None,
) -> str:
    """Fetch resource ACL via ``w.permissions.get``; returns markdown."""
    rtype = resource_type.strip().lower()
    rid = resource_id.strip()
    if rtype not in _VALID_OBJECT_TYPES:
        allowed = ", ".join(sorted(_VALID_OBJECT_TYPES))
        raise ValueError(f"resource_type must be one of: {allowed}")
    if not rid:
        raise ValueError("resource_id must not be empty")

    client = get_databricks_client(credentials)

    def _fetch() -> Any:
        return client.permissions.get(request_object_type=rtype, request_object_id=rid)

    acl = call_databricks(f"permissions.get({rtype}, {rid})", _fetch)
    return format_permissions_markdown(resource_type=rtype, resource_id=rid, acl=acl)


__all__ = ["get_permissions_markdown"]
