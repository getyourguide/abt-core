"""Databricks SQL statement execution (statement_execution API) via databricks-sdk."""

from __future__ import annotations

import time
from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import clamp_limit, enum_value, truncate_sql

_POLL_INTERVAL_SECONDS = 2
_MAX_POLL_SECONDS = 150
_TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELED", "CLOSED"})


def _statement_error(status: Any) -> str | None:
    error = getattr(status, "error", None)
    if error is None:
        return None
    message = getattr(error, "message", None)
    error_code = enum_value(getattr(error, "error_code", None))
    if error_code and message:
        return f"[{error_code}] {message}"
    return message or error_code


def _wait_for_terminal_state(client: Any, response: Any, max_poll_seconds: float) -> tuple[Any, bool]:
    """Poll ``get_statement`` until the statement leaves PENDING/RUNNING, bounded by a hard cap.

    Returns ``(response, timed_out)`` -- callers must check ``timed_out`` rather than
    assume a returned response is terminal, since the hard cap can be hit while the
    statement is still PENDING/RUNNING. On timeout, best-effort cancels the statement
    on the warehouse so it doesn't keep running unattended.
    """
    statement_id = getattr(response, "statement_id", None)
    deadline = time.monotonic() + max_poll_seconds
    try:
        while enum_value(getattr(getattr(response, "status", None), "state", None)) not in _TERMINAL_STATES:
            if time.monotonic() >= deadline:
                return response, True
            time.sleep(_POLL_INTERVAL_SECONDS)
            response = call_databricks(
                f"statement_execution.get_statement({statement_id})",
                lambda: client.statement_execution.get_statement(statement_id=statement_id),
            )
        return response, False
    finally:
        state = enum_value(getattr(getattr(response, "status", None), "state", None))
        if state not in _TERMINAL_STATES and statement_id is not None:
            try:
                client.statement_execution.cancel_execution(statement_id=statement_id)
            except Exception:
                pass


def execute_statement(
    statement: str,
    warehouse_id: str,
    *,
    catalog: str | None = None,
    schema: str | None = None,
    row_limit: int = 200,
    credentials: dict[str, str] | None = None,
    poll_timeout_seconds: float = _MAX_POLL_SECONDS,
) -> dict[str, Any]:
    """Run a SQL statement synchronously against a warehouse and return columns/rows.

    Statements are not inspected: DML and DDL run if the credential may run them. The tool layer
    gates this (``databricks_query_execute`` is a write tool in the ``statements`` component), so
    callers outside it must decide for themselves.

    ``poll_timeout_seconds`` bounds how long we poll after the initial 30s ``wait_timeout``;
    callers passing a large statement should raise it explicitly rather than relying on a
    hardcoded ceiling. On timeout the statement is best-effort canceled on the warehouse.
    """
    from databricks.sdk.service import sql

    sql_text = statement.strip()
    if not sql_text:
        raise ValueError("statement must not be empty")
    cap = clamp_limit(row_limit, default=200, maximum=1000)

    client = get_databricks_client(credentials)
    response = call_databricks(
        "statement_execution.execute_statement",
        lambda: client.statement_execution.execute_statement(
            statement=sql_text,
            warehouse_id=warehouse_id,
            catalog=catalog,
            schema=schema,
            row_limit=cap,
            wait_timeout="30s",
            disposition=sql.Disposition.INLINE,
            format=sql.Format.JSON_ARRAY,
        ),
    )
    response, timed_out = _wait_for_terminal_state(client, response, poll_timeout_seconds)

    status = getattr(response, "status", None)
    manifest = getattr(response, "manifest", None)
    result = getattr(response, "result", None)
    schema = getattr(manifest, "schema", None)

    state = enum_value(getattr(status, "state", None))
    columns = [c.name for c in (getattr(schema, "columns", None) or [])]
    rows = getattr(result, "data_array", None) or []

    error = _statement_error(status)
    if timed_out and not error:
        error = (
            f"Statement did not reach a terminal state within {poll_timeout_seconds:g}s of polling "
            f"(last observed state: {state or 'unknown'}); the statement was canceled."
        )

    return {
        "statement_id": getattr(response, "statement_id", None),
        "state": state,
        "error": error,
        "columns": columns,
        "rows": rows,
        "row_count": (getattr(manifest, "total_row_count", None)) or len(rows),
        "truncated": bool(getattr(manifest, "truncated", False)),
        "sql": sql_text,
    }


def _escape_markdown_cell(value: Any) -> str:
    """Escape ``|`` and newlines so arbitrary SQL results can't break the table layout."""
    if value is None:
        return ""
    return str(value).replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def format_statement_result_markdown(info: dict[str, Any]) -> str:
    lines = [f"# Statement result: {info.get('statement_id')}", ""]
    lines.append(f"- **State**: {info.get('state')}")
    lines.append(f"- **SQL**: `{truncate_sql(str(info.get('sql') or ''))}`")
    if info.get("error"):
        lines.extend(["", "## Error", "", str(info["error"])])
        return "\n".join(lines)

    columns = info.get("columns") or []
    rows = info.get("rows") or []
    lines.append(f"- **Rows returned**: {len(rows)} (total: {info.get('row_count')})")
    if info.get("truncated"):
        lines.append("- **Truncated**: yes (raise row_limit or narrow the query)")
    if columns:
        header = [_escape_markdown_cell(c) for c in columns]
        lines.extend(["", "| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"])
        for row in rows:
            lines.append("| " + " | ".join(_escape_markdown_cell(v) for v in row) + " |")
    return "\n".join(lines)


def execute_statement_markdown(
    statement: str,
    warehouse_id: str,
    *,
    catalog: str | None = None,
    schema: str | None = None,
    row_limit: int = 200,
    credentials: dict[str, str] | None = None,
    poll_timeout_seconds: float = _MAX_POLL_SECONDS,
) -> str:
    """Run a SQL statement; returns markdown (single choke point for tools and retrievers)."""
    info = execute_statement(
        statement,
        warehouse_id,
        catalog=catalog,
        schema=schema,
        row_limit=row_limit,
        credentials=credentials,
        poll_timeout_seconds=poll_timeout_seconds,
    )
    return format_statement_result_markdown(info)
