"""Tests for notebook export in ``abt.integrations.databricks.notebooks``."""

from __future__ import annotations

import base64
from unittest.mock import MagicMock, patch

from abt.integrations.databricks.notebooks import export_notebook_source, format_notebook_export_markdown


def test_export_notebook_source_decodes_content() -> None:
    payload = base64.b64encode(b"-- Databricks notebook source\nSELECT 1").decode()
    response = MagicMock(content=payload)
    mock_client = MagicMock()
    mock_client.workspace.export.return_value = response

    with (
        patch(
            "abt.integrations.databricks.notebooks.get_databricks_client",
            return_value=mock_client,
        ),
        patch(
            "abt.integrations.databricks.notebooks._export_format_source",
            return_value="SOURCE",
        ),
    ):
        text = export_notebook_source("/Shared/demo")

    assert "SELECT 1" in text
    md = format_notebook_export_markdown("/Shared/demo", text)
    assert "/Shared/demo" in md
    assert "SELECT 1" in md


def test_export_notebook_source_rejects_oversized_payload(monkeypatch) -> None:
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "100")
    huge = base64.b64encode(b"x" * 500).decode()
    response = MagicMock(content=huge)
    mock_client = MagicMock()
    mock_client.workspace.export.return_value = response

    with (
        patch(
            "abt.integrations.databricks.notebooks.get_databricks_client",
            return_value=mock_client,
        ),
        patch(
            "abt.integrations.databricks.notebooks._export_format_source",
            return_value="SOURCE",
        ),
    ):
        try:
            export_notebook_source("/Shared/demo")
            raise AssertionError("expected ValueError")
        except ValueError as exc:
            assert "too large" in str(exc).lower()
