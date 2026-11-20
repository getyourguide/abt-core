"""Tests for notebook editor URL resolution in ``abt.integrations.databricks.notebooks``."""

from __future__ import annotations

import base64
from unittest.mock import MagicMock, patch

from abt.integrations.databricks.notebooks import (
    fetch_notebook_markdown,
    format_notebook_debug_markdown,
    get_notebook_command_info,
    get_notebook_object_info,
    resolve_notebook_workspace_path,
)


def test_get_notebook_object_info() -> None:
    mock_client = MagicMock()
    mock_client.api_client.do.return_value = {
        "notebook_name": "airflow",
        "notebook_language": "PYTHON",
        "folder": "folders/1",
        "notebook_metadata": {"pythonIndentUnit": 4},
    }

    with patch("abt.integrations.databricks.notebooks.get_databricks_client", return_value=mock_client):
        info = get_notebook_object_info("1000000000000001")

    assert info["notebook_name"] == "airflow"
    assert info["notebook_language"] == "PYTHON"


def test_get_notebook_command_info() -> None:
    mock_client = MagicMock()
    mock_client.api_client.do.return_value = {
        "command_text": "%sql\nSELECT 1",
        "title": "",
        "metadata": {"rowLimit": 10000},
    }

    with patch("abt.integrations.databricks.notebooks.get_databricks_client", return_value=mock_client):
        info = get_notebook_command_info("1000000000000001", "1000000000000002")

    assert "SELECT 1" in info["command_text"]


def test_resolve_notebook_workspace_path() -> None:
    obj = MagicMock()
    obj.object_id = 1000000000000001
    obj.path = "/Users/alice@example.com/airflow"
    obj.object_type = "NOTEBOOK"

    mock_client = MagicMock()
    mock_client.workspace.list.return_value = [obj]

    with (
        patch("abt.integrations.databricks.notebooks.get_databricks_client", return_value=mock_client),
        patch(
            "abt.integrations.databricks.notebooks._get_current_user_email",
            return_value="alice@example.com",
        ),
    ):
        path = resolve_notebook_workspace_path("1000000000000001")

    assert path == "/Users/alice@example.com/airflow"


def test_fetch_notebook_markdown_editor_url() -> None:
    url = "https://dbc.example.com/editor/notebooks/1000000000000001#command/1000000000000002"
    payload = base64.b64encode(b"// Databricks notebook source\nprint(1)").decode()
    export_response = MagicMock(content=payload)

    mock_client = MagicMock()
    mock_client.api_client.do.side_effect = [
        {
            "notebook_name": "airflow",
            "notebook_language": "PYTHON",
            "folder": "folders/1",
            "notebook_metadata": {},
        },
        {"command_text": "%sql\nSELECT 1", "title": "", "metadata": {}},
    ]
    mock_client.workspace.export.return_value = export_response

    obj = MagicMock()
    obj.object_id = 1000000000000001
    obj.path = "/Users/alice@example.com/airflow"
    obj.object_type = "NOTEBOOK"
    mock_client.workspace.list.return_value = [obj]

    with (
        patch("abt.integrations.databricks.notebooks.get_databricks_client", return_value=mock_client),
        patch(
            "abt.integrations.databricks.notebooks._get_current_user_email",
            return_value="alice@example.com",
        ),
        patch(
            "abt.integrations.databricks.notebooks._export_format_source",
            return_value="SOURCE",
        ),
    ):
        md = fetch_notebook_markdown(url)

    assert "Command 1000000000000002" in md
    assert "SELECT 1" in md
    assert "print(1)" in md


def test_format_notebook_debug_markdown_command_only() -> None:
    md = format_notebook_debug_markdown(
        path=None,
        object_info={"notebook_object_id": "1", "notebook_name": "demo"},
        command_info={"command_id": "9", "command_text": "raise Exception('fail')"},
        content=None,
    )
    assert "Command 9" in md
    assert "raise Exception" in md
