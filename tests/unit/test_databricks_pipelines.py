"""Tests for ``abt.integrations.databricks.pipelines``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.integrations.databricks.pipelines import (
    fetch_pipeline_events_markdown,
    list_pipeline_events,
)


def _client(events: list, **pipeline_fields) -> MagicMock:
    from databricks.sdk.service import pipelines

    client = MagicMock()
    client.pipelines.get.return_value = pipelines.GetPipelineResponse(
        pipeline_id="p1",
        name="ingest",
        state=pipelines.PipelineState.FAILED,
        latest_updates=[pipelines.UpdateStateInfo(update_id="u1", state=pipelines.UpdateStateInfoState.FAILED)],
        **pipeline_fields,
    )
    client.pipelines.list_pipeline_events.side_effect = lambda *_, **__: iter(events)
    return client


def _error_event(message: str = "flow failed") -> object:
    from databricks.sdk.service import pipelines

    return pipelines.PipelineEvent(
        timestamp="2026-11-01T10:00:00Z",
        level=pipelines.EventLevel.ERROR,
        event_type="update_progress",
        message=message,
        origin=pipelines.Origin(flow_name="orders", update_id="u1"),
        error=pipelines.ErrorDetail(
            exceptions=[pipelines.SerializedException(class_name="AnalysisException", message="table not found")]
        ),
    )


def test_events_show_state_flow_and_exception() -> None:
    with patch("abt.integrations.databricks.pipelines.get_databricks_client", return_value=_client([_error_event()])):
        md = fetch_pipeline_events_markdown("p1")

    assert "# Pipeline: ingest" in md
    assert "FAILED" in md
    assert "Latest update**: u1" in md
    assert "in `orders`: flow failed" in md
    assert "AnalysisException: table not found" in md


def test_events_are_filtered_by_level_and_stop_reading_at_the_cap() -> None:
    """The event log is unbounded; the iterator pages until exhausted unless the cap stops it."""
    consumed = 0

    def _endless():
        nonlocal consumed
        for _ in range(10_000):
            consumed += 1
            yield _error_event()

    client = _client([])
    client.pipelines.list_pipeline_events.side_effect = lambda *_, **__: _endless()
    with patch("abt.integrations.databricks.pipelines.get_databricks_client", return_value=client):
        _, events, more = list_pipeline_events("p1", level="warn", limit=3)

    assert (len(events), more, consumed) == (3, True, 4)
    assert client.pipelines.list_pipeline_events.call_args.kwargs["filter"] == "level='WARN'"


def test_no_events_says_so() -> None:
    with patch("abt.integrations.databricks.pipelines.get_databricks_client", return_value=_client([])):
        assert "No ERROR events found." in fetch_pipeline_events_markdown("p1")


@pytest.mark.parametrize("bad", ["FATAL", "level='ERROR' OR 1=1", ""])
def test_levels_outside_the_closed_set_are_rejected_before_any_call(bad: str) -> None:
    """The level is interpolated into the API's filter expression, so only the known values may reach it."""
    client = _client([])
    with (
        patch("abt.integrations.databricks.pipelines.get_databricks_client", return_value=client),
        pytest.raises(ValueError, match="level must be one of"),
    ):
        list_pipeline_events("p1", level=bad)
    client.pipelines.get.assert_not_called()


def test_missing_health_is_not_printed_as_none() -> None:
    from databricks.sdk.service import pipelines

    client = _client([])
    with patch("abt.integrations.databricks.pipelines.get_databricks_client", return_value=client):
        assert "health" not in fetch_pipeline_events_markdown("p1")
        client.pipelines.get.return_value.health = pipelines.GetPipelineResponseHealth.UNHEALTHY
        assert "FAILED, health UNHEALTHY" in fetch_pipeline_events_markdown("p1")
