"""Tests for ``abt.integrations.databricks.utils``."""

from __future__ import annotations

from abt.integrations.databricks.utils import (
    build_job_page_url,
    build_run_page_url,
    extract_cluster_id,
    extract_job_id,
    extract_query_id,
    extract_run_id,
    extract_warehouse_id,
    truncate_sql,
)


def test_extract_cluster_id_from_url() -> None:
    url = "https://dbc.example.com/#setting/clusters/0123-456789-abcd/configuration"
    assert extract_cluster_id(url) == "0123-456789-abcd"


def test_extract_cluster_id_passthrough() -> None:
    assert extract_cluster_id("0123-456789-abcd") == "0123-456789-abcd"


def test_extract_job_id_from_hash_url() -> None:
    assert extract_job_id("https://dbc.example.com/#job/12345") == "12345"


def test_extract_job_id_from_path() -> None:
    assert extract_job_id("https://dbc.example.com/jobs/99") == "99"


def test_extract_run_id_from_hash_url() -> None:
    assert extract_run_id("https://dbc.example.com/#job/123/run/456789") == "456789"


def test_extract_run_id_from_path() -> None:
    assert extract_run_id("https://dbc.example.com/jobs/123/runs/456789") == "456789"


def test_extract_run_id_with_query_params() -> None:
    url = "https://dbc.example.com/jobs/1000000000000001/runs/1000000000000002?o=1000000000000003"
    assert extract_run_id(url) == "1000000000000002"


def test_extract_query_history_id_from_url() -> None:
    from abt.integrations.databricks.utils import extract_endpoint_id, extract_query_history_id

    url = "https://dbc.example.com/sql/history?endpointId=0000000000000001&queryId=00000000-0000-0000-0000-000000000002"
    assert extract_query_history_id(url) == "00000000-0000-0000-0000-000000000002"
    assert extract_endpoint_id(url) == "0000000000000001"


def test_extract_notebook_editor_ids() -> None:
    from abt.integrations.databricks.utils import (
        extract_command_id,
        extract_notebook_object_id,
        is_editor_notebook_url,
    )

    url = "https://dbc.example.com/editor/notebooks/1000000000000001#command/1000000000000002"
    assert extract_notebook_object_id(url) == "1000000000000001"
    assert extract_command_id(url) == "1000000000000002"
    assert is_editor_notebook_url(url) is True
    assert is_editor_notebook_url("/Shared/demo") is False


def test_clamp_limit() -> None:
    from abt.integrations.databricks.utils import clamp_limit

    assert clamp_limit(0, default=10, maximum=100) == 10
    assert clamp_limit(-1, default=10, maximum=100) == 10
    assert clamp_limit(5, default=10, maximum=100) == 5
    assert clamp_limit(500, default=10, maximum=100) == 100


def test_extract_warehouse_id() -> None:
    url = "https://dbc.example.com/sql/warehouses/abc123def456"
    assert extract_warehouse_id(url) == "abc123def456"


def test_extract_query_id() -> None:
    url = "https://dbc.example.com/sql/queries/01234567-89ab-cdef"
    assert extract_query_id(url) == "01234567-89ab-cdef"


def test_build_page_urls() -> None:
    host = "https://dbc.example.com"
    assert build_job_page_url(host, 42) == "https://dbc.example.com/#job/42"
    assert build_run_page_url(host, 42, 99) == "https://dbc.example.com/#job/42/run/99"


def test_truncate_sql() -> None:
    long_sql = "SELECT " + "x" * 600
    truncated = truncate_sql(long_sql, max_chars=100)
    assert len(truncated) == 100
    assert truncated.endswith("...")


def test_format_databricks_error_includes_context() -> None:
    from abt.integrations.databricks.client import format_databricks_error

    class FakeError(Exception):
        error_code = "PERMISSION_DENIED"

    msg = format_databricks_error(FakeError("nope"), context="clusters.get")
    assert "clusters.get" in msg
    assert "PERMISSION_DENIED" in msg


def test_take_page_reports_whether_more_exist_and_stops_reading() -> None:
    from abt.integrations.databricks.utils import take_page

    seen = []

    def _items():
        for i in range(100):
            seen.append(i)
            yield i

    page, more = take_page(_items(), 3)
    assert page == [0, 1, 2]
    assert more is True
    assert seen == [0, 1, 2, 3]
    assert take_page([1, 2], 3) == ([1, 2], False)


def test_truncate_text_says_how_much_was_cut() -> None:
    from abt.integrations.databricks.utils import truncate_text

    assert truncate_text("x" * 15, max_chars=10) == "x" * 10 + "\n[... 5 more characters cut]"
    assert truncate_text("short", max_chars=10) == "short"


def test_format_epoch_ms_is_iso_utc() -> None:
    from abt.integrations.databricks.utils import format_epoch_ms

    assert format_epoch_ms(1_700_000_000_000) == "2023-11-14T22:13:20Z"
    assert format_epoch_ms(None) is None
    assert format_epoch_ms(0) is None


def test_truncate_ends_keeps_the_head_and_the_tail() -> None:
    """A traceback ends with the exception and logs end with the failure; a head-only cut dropped exactly that."""
    from abt.integrations.databricks.utils import truncate_ends

    text = "HEAD" + "m" * 100 + "TAIL"
    out = truncate_ends(text, max_chars=30, head_chars=10)
    assert out.startswith("HEADmmmmmm\n[... 78 characters cut from the middle]\n")
    assert out.endswith("TAIL")
    assert truncate_ends("short", max_chars=30, head_chars=10) == "short"


def test_iso_to_epoch_ms_accepts_dates_and_zones_and_defaults_to_utc() -> None:
    import pytest

    from abt.integrations.databricks.utils import iso_to_epoch_ms

    assert iso_to_epoch_ms("2026-11-01", name="t") == iso_to_epoch_ms("2026-11-01T00:00:00Z", name="t")
    assert iso_to_epoch_ms("2026-11-01T01:00:00+01:00", name="t") == iso_to_epoch_ms("2026-11-01", name="t")
    assert iso_to_epoch_ms("  ", name="t") is None
    with pytest.raises(ValueError, match="started_after must be an ISO-8601 timestamp"):
        iso_to_epoch_ms("yesterday", name="started_after")
