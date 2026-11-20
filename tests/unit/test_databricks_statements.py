"""Tests for ``abt.integrations.databricks.statements``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from abt.integrations.databricks.statements import execute_statement, format_statement_result_markdown


def _statement_response(*, state: str, columns=None, rows=None, error=None, truncated=False, total=None):
    response = MagicMock()
    response.statement_id = "stmt-1"
    response.status = MagicMock(state=MagicMock(value=state), error=error)
    if columns is not None:
        response.manifest = MagicMock(truncated=truncated, total_row_count=total)
        response.manifest.schema.columns = [MagicMock(name=c) for c in columns]
        for col_mock, name in zip(response.manifest.schema.columns, columns, strict=True):
            col_mock.name = name
    else:
        response.manifest = None
    response.result = MagicMock(data_array=rows) if rows is not None else None
    return response


def test_execute_statement_succeeded() -> None:
    response = _statement_response(state="SUCCEEDED", columns=["id", "name"], rows=[["1", "alice"]], total=1)
    mock_client = MagicMock()
    mock_client.statement_execution.execute_statement.return_value = response

    with patch(
        "abt.integrations.databricks.statements.get_databricks_client",
        return_value=mock_client,
    ):
        info = execute_statement("SELECT 1", "wh-1")

    assert info["state"] == "SUCCEEDED"
    assert info["columns"] == ["id", "name"]
    assert info["rows"] == [["1", "alice"]]
    md = format_statement_result_markdown(info)
    assert "alice" in md
    assert "SUCCEEDED" in md


def test_execute_statement_polls_until_terminal() -> None:
    pending = _statement_response(state="PENDING")
    succeeded = _statement_response(state="SUCCEEDED", columns=["c"], rows=[["1"]], total=1)
    mock_client = MagicMock()
    mock_client.statement_execution.execute_statement.return_value = pending
    mock_client.statement_execution.get_statement.return_value = succeeded

    with (
        patch("abt.integrations.databricks.statements.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.statements.time.sleep"),
    ):
        info = execute_statement("SELECT 1", "wh-1")

    assert info["state"] == "SUCCEEDED"
    mock_client.statement_execution.get_statement.assert_called_once_with(statement_id="stmt-1")


def test_execute_statement_failed_surfaces_error() -> None:
    error = MagicMock(message="table not found", error_code=MagicMock(value="NOT_FOUND"))
    response = _statement_response(state="FAILED", error=error)
    mock_client = MagicMock()
    mock_client.statement_execution.execute_statement.return_value = response

    with patch(
        "abt.integrations.databricks.statements.get_databricks_client",
        return_value=mock_client,
    ):
        info = execute_statement("SELECT * FROM missing", "wh-1")

    assert info["state"] == "FAILED"
    assert "table not found" in info["error"]
    md = format_statement_result_markdown(info)
    assert "table not found" in md


def test_execute_statement_polling_timeout_surfaces_error() -> None:
    pending = _statement_response(state="PENDING")
    mock_client = MagicMock()
    mock_client.statement_execution.execute_statement.return_value = pending
    mock_client.statement_execution.get_statement.return_value = pending

    deadlines = iter([0.0, 1000.0])
    with (
        patch("abt.integrations.databricks.statements.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.statements.time.sleep"),
        patch("abt.integrations.databricks.statements.time.monotonic", side_effect=lambda: next(deadlines)),
    ):
        info = execute_statement("SELECT 1", "wh-1")

    assert info["state"] == "PENDING"
    assert "did not reach a terminal state" in info["error"]
    mock_client.statement_execution.cancel_execution.assert_called_once_with(statement_id="stmt-1")


def test_execute_statement_poll_timeout_seconds_is_configurable() -> None:
    pending = _statement_response(state="PENDING")
    mock_client = MagicMock()
    mock_client.statement_execution.execute_statement.return_value = pending
    mock_client.statement_execution.get_statement.return_value = pending

    deadlines = iter([0.0, 1000.0])
    with (
        patch("abt.integrations.databricks.statements.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.statements.time.sleep"),
        patch("abt.integrations.databricks.statements.time.monotonic", side_effect=lambda: next(deadlines)),
    ):
        info = execute_statement("SELECT 1", "wh-1", poll_timeout_seconds=5)

    assert "5s of polling" in info["error"]


def test_execute_statement_does_not_cancel_terminal_statement() -> None:
    response = _statement_response(state="SUCCEEDED", columns=["c"], rows=[["1"]], total=1)
    mock_client = MagicMock()
    mock_client.statement_execution.execute_statement.return_value = response

    with patch("abt.integrations.databricks.statements.get_databricks_client", return_value=mock_client):
        execute_statement("SELECT 1", "wh-1")

    mock_client.statement_execution.cancel_execution.assert_not_called()


def test_format_statement_result_markdown_escapes_pipes_and_newlines() -> None:
    info = {
        "statement_id": "stmt-1",
        "state": "SUCCEEDED",
        "error": None,
        "columns": ["a|b"],
        "rows": [["line1\nline2"]],
        "row_count": 1,
        "truncated": False,
        "sql": "SELECT 1",
    }
    md = format_statement_result_markdown(info)
    lines = [line for line in md.splitlines() if line.startswith("|")]
    assert lines[0] == "| a\\|b |"
    assert lines[2] == "| line1 line2 |"


def test_execute_statement_empty_statement_raises() -> None:
    try:
        execute_statement("   ", "wh-1")
    except ValueError as exc:
        assert "empty" in str(exc)
    else:
        raise AssertionError("expected ValueError for empty statement")
