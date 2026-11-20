"""Tests for ``abt.integrations.databricks.warehouses``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from abt.integrations.databricks.warehouses import (
    format_warehouse_list_markdown,
    format_warehouse_markdown,
    get_warehouse_info,
    list_warehouses,
)


def test_get_warehouse_info_and_format() -> None:
    wh = MagicMock()
    wh.id = "abc123"
    wh.name = "prod-wh"
    wh.state = MagicMock(value="RUNNING")
    wh.cluster_size = "Small"
    wh.min_num_clusters = 1
    wh.max_num_clusters = 2
    wh.auto_stop_mins = 10
    wh.warehouse_type = MagicMock(value="PRO")
    wh.enable_serverless_compute = False
    wh.creator_name = "alice"
    wh.tags = None

    mock_client = MagicMock()
    mock_client.warehouses.get.return_value = wh

    with patch(
        "abt.integrations.databricks.warehouses.get_databricks_client",
        return_value=mock_client,
    ):
        info = get_warehouse_info("abc123")

    assert info["name"] == "prod-wh"
    md = format_warehouse_markdown(info)
    assert "prod-wh" in md


def test_list_warehouses() -> None:
    warehouses = [
        MagicMock(id=f"wh-{i}", name=f"wh-{i}", state=MagicMock(value="RUNNING"), cluster_size="Small")
        for i in range(5)
    ]

    def _iter():
        yield from warehouses

    mock_client = MagicMock()
    mock_client.warehouses.list.return_value = _iter()

    with patch(
        "abt.integrations.databricks.warehouses.get_databricks_client",
        return_value=mock_client,
    ):
        items, _more = list_warehouses(limit=2)

    assert len(items) == 2
    assert items[0]["id"] == "wh-0"
    md = format_warehouse_list_markdown(items)
    assert "wh-0" in md
