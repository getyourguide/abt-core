"""Tests for ``abt.integrations.databricks.clusters``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from abt.integrations.databricks.clusters import (
    format_cluster_markdown,
    get_cluster_info,
    start_cluster,
    terminate_cluster,
)


def test_get_cluster_info_and_format() -> None:
    cluster = MagicMock()
    cluster.cluster_id = "0123-abc"
    cluster.cluster_name = "dev-cluster"
    cluster.state = MagicMock(value="RUNNING")
    cluster.spark_version = "14.3.x-scala2.12"
    cluster.node_type_id = "i3.xlarge"
    cluster.driver_node_type_id = "i3.xlarge"
    cluster.num_workers = 2
    cluster.autoscale = None
    cluster.creator_user_name = "alice@example.com"

    mock_client = MagicMock()
    mock_client.clusters.get.return_value = cluster

    with patch(
        "abt.integrations.databricks.clusters.get_databricks_client",
        return_value=mock_client,
    ):
        info = get_cluster_info("0123-abc")

    assert info["cluster_name"] == "dev-cluster"
    assert info["state"] == "RUNNING"
    md = format_cluster_markdown(info)
    assert "# Cluster: dev-cluster" in md
    assert "RUNNING" in md


def test_start_and_terminate_cluster() -> None:
    mock_client = MagicMock()

    with patch(
        "abt.integrations.databricks.clusters.get_databricks_client",
        return_value=mock_client,
    ):
        assert "0123-abc" in start_cluster("0123-abc")
        assert "0123-abc" in terminate_cluster("0123-abc")

    mock_client.clusters.start.assert_called_once_with("0123-abc")
    mock_client.clusters.delete.assert_called_once_with("0123-abc")


def test_cluster_markdown_says_why_a_cluster_terminated() -> None:
    """The termination reason and state message are what 'is it a capacity problem' turns on; cluster_get dropped both."""
    from databricks.sdk.service import compute

    cluster = compute.ClusterDetails(
        cluster_id="0123-abc",
        cluster_name="etl",
        state=compute.State.TERMINATED,
        state_message="Driver ran out of memory",
        termination_reason=compute.TerminationReason(
            code=compute.TerminationReasonCode.DRIVER_OUT_OF_MEMORY,
            type=compute.TerminationReasonType.CLIENT_ERROR,
            parameters={"instance_id": "i-1"},
        ),
        autotermination_minutes=30,
        spark_version="15.4.x-scala2.12",
        node_type_id="m5.xlarge",
    )
    mock_client = MagicMock()
    mock_client.clusters.get.return_value = cluster
    with patch("abt.integrations.databricks.clusters.get_databricks_client", return_value=mock_client):
        md = format_cluster_markdown(get_cluster_info("0123-abc"))

    assert "Termination**: DRIVER_OUT_OF_MEMORY (CLIENT_ERROR), instance_id=i-1" in md
    assert "State message**: Driver ran out of memory" in md
    assert "Auto-terminates after (mins)**: 30" in md


def test_cluster_markdown_distinguishes_disabled_auto_termination_from_a_missing_value() -> None:
    """Zero turns auto-termination off in the cluster API; a truthiness check printed nothing for it."""
    from databricks.sdk.service import compute

    def _md(minutes: int | None) -> str:
        cluster = compute.ClusterDetails(cluster_id="c", state=compute.State.RUNNING, autotermination_minutes=minutes)
        client = MagicMock()
        client.clusters.get.return_value = cluster
        with patch("abt.integrations.databricks.clusters.get_databricks_client", return_value=client):
            return format_cluster_markdown(get_cluster_info("c"))

    assert "Auto-termination**: disabled" in _md(0)
    assert "Auto-terminates after (mins)**: 30" in _md(30)
    assert "Auto-terminat" not in _md(None)
