"""Databricks SQL query history and saved queries via databricks-sdk."""

from __future__ import annotations

import time
from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import (
    clamp_limit,
    enum_value,
    extract_query_history_id,
    format_epoch_ms,
    more_results_line,
    take_page,
    truncate_sql,
    truncate_text,
)

# query_history.list only accepts a start-time window of up to 30 days.
_MAX_HOURS_BACK = 30 * 24
# One record is read to debug a failing statement; a list shows only a recognisable head.
_RECORD_SQL_CHARS = 30_000
_LIST_SQL_CHARS = 500


def _build_query_filter(
    *,
    warehouse_id: str | None,
    status: str | None,
    hours_back: int | None,
    statement_id: str | None = None,
    end_time_ms: int | None = None,
) -> Any:
    from databricks.sdk.service import sql

    filter_kwargs: dict[str, Any] = {}
    if hours_back is not None:
        end_ms = end_time_ms if end_time_ms is not None else int(time.time() * 1000)
        filter_kwargs["query_start_time_range"] = sql.TimeRange(
            start_time_ms=end_ms - (hours_back * 3600 * 1000), end_time_ms=end_ms
        )
    if statement_id:
        filter_kwargs["statement_ids"] = [statement_id]
    if warehouse_id:
        filter_kwargs["warehouse_ids"] = [warehouse_id.strip()]
    if status:
        try:
            query_status = sql.QueryStatus(status.strip().upper())
        except ValueError as exc:
            valid = ", ".join(s.value for s in sql.QueryStatus)
            raise ValueError(f"Invalid status {status!r}; must be one of: {valid}") from exc
        filter_kwargs["statuses"] = [query_status]
    return sql.QueryFilter(**filter_kwargs)


def _history_item(query: Any, *, record: bool) -> dict[str, Any]:
    sql_text = query.query_text or ""
    return {
        "query_id": query.query_id,
        "status": enum_value(getattr(query, "status", None)),
        "user_name": getattr(query, "user_name", None) or getattr(query, "executed_as_user_name", None),
        "warehouse_id": getattr(query, "warehouse_id", None) or getattr(query, "endpoint_id", None),
        "duration_ms": getattr(query, "duration_ms", None) or getattr(query, "duration", None),
        "query_text": truncate_text(sql_text, max_chars=_RECORD_SQL_CHARS)
        if record
        else truncate_sql(sql_text, max_chars=_LIST_SQL_CHARS),
        "start_time": query.query_start_time_ms,
        "end_time": getattr(query, "query_end_time_ms", None),
        "error_message": query.error_message,
        "spark_ui_url": getattr(query, "spark_ui_url", None),
        "rows_produced": getattr(query, "rows_produced", None),
        "statement_type": enum_value(getattr(query, "statement_type", None)),
    }


def list_query_history(
    *,
    warehouse_id: str | None = None,
    status: str | None = None,
    hours_back: int = 24,
    limit: int = 25,
    end_time_ms: int | None = None,
    credentials: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Recent SQL executions, newest first, and whether more exist beyond *limit*."""
    client = get_databricks_client(credentials)
    cap = clamp_limit(limit, default=25, maximum=100)
    hours = min(max(1, hours_back), _MAX_HOURS_BACK)
    response = call_databricks(
        "query_history.list",
        lambda: client.query_history.list(
            filter_by=_build_query_filter(
                warehouse_id=warehouse_id, status=status, hours_back=hours, end_time_ms=end_time_ms
            ),
            max_results=cap,
        ),
    )
    rows = getattr(response, "res", None) or getattr(response, "responses", None) or []
    items, more = take_page(rows, cap)
    return [_history_item(q, record=False) for q in items], more or getattr(response, "has_next_page", False) is True


def format_query_history_markdown(items: list[dict[str, Any]], *, more: bool = False) -> str:
    if not items:
        return "No query history found for the given filters."
    lines = ["# Query History", ""]
    for query in items:
        lines.append(f"## Query {query.get('query_id')}")
        lines.append(f"- **Status**: {query.get('status')}")
        lines.append(f"- **User**: {query.get('user_name')}")
        lines.append(f"- **Warehouse**: {query.get('warehouse_id')}")
        lines.append(f"- **Duration (ms)**: {query.get('duration_ms')}")
        if start := format_epoch_ms(query.get("start_time")):
            lines.append(f"- **Start**: {start}")
        if query.get("query_text"):
            lines.append(f"- **SQL**: `{query['query_text']}`")
        if query.get("error_message"):
            lines.append(f"- **Error**: {query['error_message']}")
        lines.append("")
    text = "\n".join(lines).rstrip()
    return text + more_results_line(len(items), narrow_with="warehouse_id, status or hours_back") if more else text


def get_query_history_entry(
    query_id_or_url: str,
    credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One SQL execution by id (not a saved query definition), via the documented list filter."""
    query_id = extract_query_history_id(query_id_or_url).strip()
    if not query_id:
        raise ValueError("query_id must not be empty")
    client = get_databricks_client(credentials)
    response = call_databricks(
        f"query_history.list(statement_ids=[{query_id}])",
        lambda: client.query_history.list(
            filter_by=_build_query_filter(warehouse_id=None, status=None, hours_back=None, statement_id=query_id),
            include_metrics=True,
            max_results=1,
        ),
    )
    rows = [r for r in (getattr(response, "res", None) or []) if str(r.query_id).lower() == query_id.lower()]
    if not rows:
        raise ValueError(
            f"No query history record for {query_id!r}. History keeps the statement id shown in the "
            "/sql/history URL; list recent runs with databricks_query_history_list instead."
        )
    return _history_item(rows[0], record=True)


def format_query_history_entry_markdown(entry: dict[str, Any]) -> str:
    lines = [f"# Query History: {entry.get('query_id')}", ""]
    lines.append(f"- **Status**: {entry.get('status')}")
    if entry.get("user_name"):
        lines.append(f"- **User**: {entry['user_name']}")
    if entry.get("warehouse_id"):
        lines.append(f"- **Warehouse**: {entry['warehouse_id']}")
    if entry.get("statement_type"):
        lines.append(f"- **Statement type**: {entry['statement_type']}")
    if entry.get("duration_ms") is not None:
        lines.append(f"- **Duration (ms)**: {entry['duration_ms']}")
    if start := format_epoch_ms(entry.get("start_time")):
        lines.append(f"- **Start**: {start}")
    if end := format_epoch_ms(entry.get("end_time")):
        lines.append(f"- **End**: {end}")
    if entry.get("rows_produced") is not None:
        lines.append(f"- **Rows produced**: {entry['rows_produced']}")
    if entry.get("spark_ui_url"):
        lines.append(f"- **Spark UI**: {entry['spark_ui_url']}")
    if entry.get("error_message"):
        lines.extend(["", "## Error", "", "```", str(entry["error_message"]), "```"])
    if entry.get("query_text"):
        lines.extend(["", "## SQL", "", "```sql", entry["query_text"], "```"])
    return "\n".join(lines)


def fetch_query_history_entry_markdown(
    query_id_or_url: str,
    credentials: dict[str, str] | None = None,
) -> str:
    """Get one SQL query-history record; returns markdown (single choke point)."""
    return format_query_history_entry_markdown(get_query_history_entry(query_id_or_url, credentials))


def get_saved_query(query_id: str, credentials: dict[str, str] | None = None) -> dict[str, Any]:
    client = get_databricks_client(credentials)
    query = call_databricks(f"queries.get({query_id})", lambda: client.queries.get(id=query_id))
    tags = query.tags or []
    return {
        "id": query.id,
        "display_name": query.display_name,
        "description": query.description,
        "warehouse_id": query.warehouse_id,
        "query_text": query.query_text,
        "owner_user_name": query.owner_user_name,
        "tags": list(tags),
    }


def format_saved_query_markdown(info: dict[str, Any]) -> str:
    lines = [
        f"# Saved Query: {info.get('display_name') or info.get('id')}",
        "",
        f"- **ID**: {info.get('id')}",
        f"- **Warehouse**: {info.get('warehouse_id')}",
    ]
    if info.get("description"):
        lines.append(f"- **Description**: {info['description']}")
    if info.get("owner_user_name"):
        lines.append(f"- **Owner**: {info['owner_user_name']}")
    if info.get("tags"):
        lines.append(f"- **Tags**: {', '.join(info['tags'])}")
    if info.get("query_text"):
        lines.extend(["", "## SQL", "", "```sql", info["query_text"], "```"])
    return "\n".join(lines)


def query_history_markdown(
    *,
    query_id_or_url: str | None = None,
    warehouse_id: str | None = None,
    status: str | None = None,
    hours_back: int = 24,
    limit: int = 25,
    end_time_ms: int | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """List or fetch SQL query history; returns markdown (single choke point for tools)."""
    if query_id_or_url and query_id_or_url.strip():
        return fetch_query_history_entry_markdown(query_id_or_url.strip(), credentials)
    return list_query_history_markdown(
        warehouse_id=warehouse_id,
        status=status,
        hours_back=hours_back,
        limit=limit,
        end_time_ms=end_time_ms,
        credentials=credentials,
    )


def list_query_history_markdown(
    *,
    warehouse_id: str | None = None,
    status: str | None = None,
    hours_back: int = 24,
    limit: int = 25,
    end_time_ms: int | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """List SQL query history; returns markdown (single choke point for tools and retrievers)."""
    items, more = list_query_history(
        warehouse_id=warehouse_id,
        status=status,
        hours_back=hours_back,
        limit=limit,
        end_time_ms=end_time_ms,
        credentials=credentials,
    )
    return format_query_history_markdown(items, more=more)


def fetch_saved_query_markdown(query_id: str, credentials: dict[str, str] | None = None) -> str:
    """Get saved query definition; returns markdown (single choke point for tools and retrievers)."""
    return format_saved_query_markdown(get_saved_query(query_id, credentials))
