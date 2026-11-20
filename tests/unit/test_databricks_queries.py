"""Tests for ``abt.integrations.databricks.queries``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from abt.integrations.databricks.queries import (
    _build_query_filter,
    format_query_history_entry_markdown,
    format_query_history_markdown,
    format_saved_query_markdown,
    get_query_history_entry,
    get_saved_query,
    list_query_history,
    query_history_markdown,
)


def test_build_query_filter_status_becomes_enum_not_raw_string() -> None:
    """Regression: databricks.sdk.service.sql.QueryFilter.statuses expects
    QueryStatus enum members. Passing a raw string raises
    AttributeError: 'str' object has no attribute 'value' inside the SDK's
    own serialization, which got silently swallowed into a "[ERROR] ..."
    string while the enclosing tool result still reported status: 'success'."""
    from databricks.sdk.service import sql

    query_filter = _build_query_filter(warehouse_id=None, status="finished", hours_back=24)
    assert query_filter.statuses == [sql.QueryStatus.FINISHED]
    assert query_filter.as_dict()["statuses"] == ["FINISHED"]


def test_build_query_filter_invalid_status_raises_clear_error() -> None:
    try:
        _build_query_filter(warehouse_id=None, status="not_a_real_status", hours_back=24)
    except ValueError as exc:
        assert "not_a_real_status" in str(exc)
        assert "FINISHED" in str(exc)
    else:
        raise AssertionError("expected ValueError for an invalid status")


def test_list_query_history() -> None:
    query = MagicMock()
    query.query_id = "q-1"
    query.status = MagicMock(value="FAILED")
    query.user_name = "alice"
    query.warehouse_id = "wh-1"
    query.duration_ms = 5000
    query.query_text = "SELECT 1"
    query.query_start_time_ms = 1_700_000_000_000
    query.error_message = "timeout"

    response = MagicMock()
    response.res = [query]

    mock_client = MagicMock()
    mock_client.query_history.list.return_value = response

    with (
        patch(
            "abt.integrations.databricks.queries.get_databricks_client",
            return_value=mock_client,
        ),
        patch(
            "abt.integrations.databricks.queries._build_query_filter",
            return_value=MagicMock(),
        ),
    ):
        items, more = list_query_history(warehouse_id="wh-1", status="FAILED", limit=10)

    assert len(items) == 1
    assert more is False
    assert items[0]["query_id"] == "q-1"
    md = format_query_history_markdown(items)
    assert "FAILED" in md
    assert "timeout" in md


def test_get_saved_query() -> None:
    query = MagicMock()
    query.id = "saved-1"
    query.display_name = "My Query"
    query.description = "desc"
    query.warehouse_id = "wh-1"
    query.query_text = "SELECT * FROM t"
    query.owner_user_name = "bob"
    query.tags = ["tag1"]

    mock_client = MagicMock()
    mock_client.queries.get.return_value = query

    with patch(
        "abt.integrations.databricks.queries.get_databricks_client",
        return_value=mock_client,
    ):
        info = get_saved_query("saved-1")

    assert info["display_name"] == "My Query"
    md = format_saved_query_markdown(info)
    assert "My Query" in md
    assert "SELECT * FROM t" in md


def test_get_query_history_entry() -> None:
    """The single-record lookup uses the documented statement_ids filter, not an undocumented endpoint."""
    from databricks.sdk.service import sql

    info = sql.QueryInfo(
        query_id="00000000-0000-0000-0000-000000000002",
        status=sql.QueryStatus.FINISHED,
        user_name="dataplatform@example.com",
        endpoint_id="0000000000000001",
        query_text="SELECT 1",
        query_start_time_ms=1779327681712,
        query_end_time_ms=1779327687882,
        spark_ui_url="https://example/sparkui",
        rows_produced=1,
    )
    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=[info])

    url = "https://dbc.example.com/sql/history?endpointId=0000000000000001&queryId=00000000-0000-0000-0000-000000000002"
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        entry = get_query_history_entry(url)
        assert entry["query_id"] == "00000000-0000-0000-0000-000000000002"
        assert entry["warehouse_id"] == "0000000000000001"
        md = query_history_markdown(query_id_or_url=url)

    kwargs = mock_client.query_history.list.call_args.kwargs
    assert kwargs["filter_by"].statement_ids == ["00000000-0000-0000-0000-000000000002"]
    assert kwargs["include_metrics"] is True
    assert "FINISHED" in md
    assert "0000000000000001" in md
    assert "2026-05-" in md
    assert format_query_history_entry_markdown(entry).startswith("# Query History:")


def test_get_query_history_entry_unknown_id_steers_to_the_list_tool() -> None:
    from databricks.sdk.service import sql

    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=None)
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        try:
            get_query_history_entry("00000000-0000-0000-0000-000000000009")
        except ValueError as exc:
            assert "databricks_query_history_list" in str(exc)
        else:
            raise AssertionError("expected ValueError for an unknown statement id")


def test_list_query_history_says_when_more_exist() -> None:
    from databricks.sdk.service import sql

    rows = [sql.QueryInfo(query_id=f"q-{i}", status=sql.QueryStatus.FAILED, query_text="SELECT 1") for i in range(3)]
    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=rows, has_next_page=True)
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        items, more = list_query_history(limit=3)
    assert more is True
    assert "more exist" in format_query_history_markdown(items, more=more)


def test_get_query_history_entry_rejects_a_record_for_another_statement() -> None:
    """If the backend ignores the id filter it returns the newest statement; that must not pass as the requested one."""
    from databricks.sdk.service import sql

    other = sql.QueryInfo(query_id="11111111-1111-1111-1111-111111111111", status=sql.QueryStatus.FINISHED)
    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=[other])
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        try:
            get_query_history_entry("22222222-2222-2222-2222-222222222222")
        except ValueError as exc:
            assert "No query history record" in str(exc)
        else:
            raise AssertionError("expected ValueError for a record that is not the requested statement")


def test_history_record_says_when_its_sql_was_cut() -> None:
    """A record promises the SQL up to a limit; a silent cut would let a truncated statement pass as whole."""
    from databricks.sdk.service import sql

    info = sql.QueryInfo(query_id="q-1", status=sql.QueryStatus.FAILED, query_text="SELECT " + "x, " * 12000)
    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=[info])
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        md = format_query_history_entry_markdown(get_query_history_entry("q-1"))

    assert "more characters cut" in md
    assert "```sql" in md


def test_list_query_history_window_ends_at_the_requested_time() -> None:
    """The API caps one listing at 30 days; ``end_time_ms`` is how older history is reached."""
    from databricks.sdk.service import sql

    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=[])
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        list_query_history(hours_back=24, end_time_ms=10_000_000_000)

    window = mock_client.query_history.list.call_args.kwargs["filter_by"].query_start_time_range
    assert window.end_time_ms == 10_000_000_000
    assert window.start_time_ms == 10_000_000_000 - 24 * 3600 * 1000


def test_history_record_shows_a_long_statement_whole_up_to_the_larger_budget() -> None:
    """A 4,000 character cut hid the failing part of generated SQL; records now carry up to 30,000."""
    from databricks.sdk.service import sql

    query = "SELECT " + "x, " * 3000 + "FAILING_COLUMN"
    info = sql.QueryInfo(query_id="q-1", status=sql.QueryStatus.FAILED, query_text=query)
    mock_client = MagicMock()
    mock_client.query_history.list.return_value = sql.ListQueriesResponse(res=[info])
    with patch("abt.integrations.databricks.queries.get_databricks_client", return_value=mock_client):
        md = format_query_history_entry_markdown(get_query_history_entry("q-1"))

    assert "FAILING_COLUMN" in md
    assert "characters cut" not in md
