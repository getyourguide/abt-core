"""Lakeflow Spark Declarative Pipelines: state and event log via databricks-sdk."""

from __future__ import annotations

from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import clamp_limit, enum_value, more_results_line, take_page, truncate_text

_LEVELS = frozenset({"ERROR", "WARN", "INFO"})
# list_pipeline_events may return fewer events than max_results per page, so the iterator pages for us;
# this only sizes each page.
_EVENTS_PAGE_SIZE = 100
_EXCEPTION_CHARS = 1500


def _event_dict(event: Any) -> dict[str, Any]:
    origin = getattr(event, "origin", None)
    exceptions = getattr(getattr(event, "error", None), "exceptions", None) or []
    return {
        "timestamp": getattr(event, "timestamp", None),
        "level": enum_value(getattr(event, "level", None)),
        "event_type": getattr(event, "event_type", None),
        "message": getattr(event, "message", None),
        "flow_name": getattr(origin, "flow_name", None),
        "update_id": getattr(origin, "update_id", None),
        "exceptions": [
            f"{getattr(e, 'class_name', None) or 'Exception'}: {getattr(e, 'message', None) or ''}".strip()
            for e in exceptions
        ],
    }


def list_pipeline_events(
    pipeline_id: str,
    *,
    level: str = "ERROR",
    limit: int = 10,
    credentials: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """The pipeline's current state and its newest events at *level*, plus whether more exist."""
    wanted = level.strip().upper()
    if wanted not in _LEVELS:
        raise ValueError(f"level must be one of: {', '.join(sorted(_LEVELS))}")
    pid = pipeline_id.strip()
    if not pid:
        raise ValueError("pipeline_id must not be empty")
    client = get_databricks_client(credentials)
    cap = clamp_limit(limit, default=10, maximum=100)
    pipeline = call_databricks(f"pipelines.get({pid})", lambda: client.pipelines.get(pid))
    raw, more = call_databricks(
        f"pipelines.list_pipeline_events({pid})",
        lambda: take_page(
            client.pipelines.list_pipeline_events(pid, filter=f"level='{wanted}'", max_results=_EVENTS_PAGE_SIZE),
            cap,
        ),
    )
    updates = getattr(pipeline, "latest_updates", None) or []
    summary = {
        "pipeline_id": pid,
        "name": getattr(pipeline, "name", None),
        "state": enum_value(getattr(pipeline, "state", None)),
        "health": enum_value(getattr(pipeline, "health", None)),
        "cause": getattr(pipeline, "cause", None),
        "latest_update": {
            "update_id": getattr(updates[0], "update_id", None),
            "state": enum_value(getattr(updates[0], "state", None)),
        }
        if updates
        else None,
        "level": wanted,
    }
    return summary, [_event_dict(e) for e in raw], more


def format_pipeline_events_markdown(summary: dict[str, Any], events: list[dict[str, Any]], *, more: bool) -> str:
    lines = [f"# Pipeline: {summary.get('name') or summary['pipeline_id']}", ""]
    lines.append(f"- **ID**: {summary['pipeline_id']}")
    health = f", health {summary['health']}" if summary.get("health") else ""
    lines.append(f"- **State**: {summary.get('state')}{health}")
    if summary.get("cause"):
        lines.append(f"- **Cause**: {summary['cause']}")
    update = summary.get("latest_update")
    if update:
        lines.append(f"- **Latest update**: {update['update_id']} ({update['state']})")
    lines.extend(["", f"## {summary['level']} events, newest first", ""])
    if not events:
        lines.append(f"No {summary['level']} events found.")
        return "\n".join(lines)
    for event in events:
        where = f" in `{event['flow_name']}`" if event.get("flow_name") else ""
        lines.append(f"- {event.get('timestamp')} [{event.get('event_type')}]{where}: {event.get('message')}")
        for exception in event["exceptions"]:
            lines.append(f"  - {truncate_text(exception, max_chars=_EXCEPTION_CHARS)}")
    text = "\n".join(lines)
    return text + more_results_line(len(events), narrow_with="a different level") if more else text


def fetch_pipeline_events_markdown(
    pipeline_id: str,
    *,
    level: str = "ERROR",
    limit: int = 10,
    credentials: dict[str, str] | None = None,
) -> str:
    """Pipeline state and recent events; returns markdown (single choke point for tools and retrievers)."""
    summary, events, more = list_pipeline_events(pipeline_id, level=level, limit=limit, credentials=credentials)
    return format_pipeline_events_markdown(summary, events, more=more)
