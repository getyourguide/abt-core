"""Tests for the Databricks tools: the schema the model sees, input checks, and how each tool calls its backend."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pytest
from abt.integrations._resilience import IntegrationError
from abt.packages.catalog import load_package_catalog

from .conftest import load_databricks_tools, submodule

_PKG = Path(__file__).resolve().parent.parent
_WRITE_TOOLS = {
    "databricks_run_cancel",
    "databricks_job_run_now",
    "databricks_cluster_start",
    "databricks_cluster_terminate",
    "databricks_query_execute",
}


@pytest.fixture(scope="module")
def tools():
    return load_databricks_tools()


def _all(tools) -> list:
    return [getattr(tools, name) for name in tools.__all__]


def _call(tools, name: str, **kwargs) -> str:
    return getattr(tools, name).invoke(kwargs)


def test_every_tool_name_carries_the_service_prefix_and_matches_the_manifest(tools) -> None:
    """The model sees the bare function name, so ``run_get`` would be ambiguous next to other packages' tools."""
    catalog = load_package_catalog(_PKG)
    assert catalog is not None
    manifest = {tool.name for tool in catalog.iter_tools()}
    assert manifest == set(tools.__all__) == {t.name for t in _all(tools)}
    assert all(name.startswith("databricks_") for name in manifest)


def test_writes_are_exactly_the_mutating_tools_and_sql_execution_is_gated(tools) -> None:
    catalog = load_package_catalog(_PKG)
    assert catalog is not None
    writes = {tool.name for tool in catalog.iter_tools() if tool.access == "write"}
    assert writes == _WRITE_TOOLS
    execute = catalog.tool_by_name("databricks_query_execute")
    assert execute is not None
    assert execute.component == "statements"


def test_every_parameter_is_described_in_the_schema(tools) -> None:
    for tool in _all(tools):
        props = tool.args_schema.model_json_schema()["properties"]
        undocumented = [name for name, spec in props.items() if not spec.get("description")]
        assert not undocumented, f"{tool.name}: no description for {undocumented}"


def test_descriptions_say_what_to_use_instead(tools) -> None:
    for tool in _all(tools):
        assert len(tool.description) >= 250, f"{tool.name} description is too thin to pick the tool from"
    sibling = re.compile(r"databricks_[a-z_]+")
    assert all(sibling.search(t.description) for t in _all(tools) if t.name != "databricks_warehouse_get")


def test_closed_sets_are_enums_in_the_schema(tools) -> None:
    from abt.integrations.databricks.permissions import _VALID_OBJECT_TYPES

    perms = tools.databricks_permissions_get.args_schema.model_json_schema()["properties"]["resource_type"]
    assert set(perms["enum"]) == _VALID_OBJECT_TYPES
    status = tools.databricks_query_history_list.args_schema.model_json_schema()["properties"]["status"]
    assert "FAILED" in str(status)


def test_documented_default_timeouts_match_the_code(tools) -> None:
    from abt.integrations.databricks.genie import _DEFAULT_POLL_TIMEOUT_SECONDS
    from abt.integrations.databricks.statements import _MAX_POLL_SECONDS

    def _timeout_doc(tool) -> str:
        return tool.args_schema.model_json_schema()["properties"]["poll_timeout_seconds"]["description"]

    assert f"default {_MAX_POLL_SECONDS:g}" in _timeout_doc(tools.databricks_query_execute)
    assert f"default {_DEFAULT_POLL_TIMEOUT_SECONDS:g}" in _timeout_doc(tools.databricks_genie_ask)


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("databricks_run_get", {"run_id_or_url": "  "}),
        ("databricks_run_output_get", {"run_id_or_url": ""}),
        ("databricks_run_cancel", {"run_id_or_url": " "}),
        ("databricks_job_get", {"job_id_or_url": ""}),
        ("databricks_job_run_now", {"job_id_or_url": ""}),
        ("databricks_cluster_get", {"cluster_id_or_url": ""}),
        ("databricks_cluster_start", {"cluster_id_or_url": ""}),
        ("databricks_cluster_terminate", {"cluster_id_or_url": ""}),
        ("databricks_warehouse_get", {"warehouse_id_or_url": ""}),
        ("databricks_query_get", {"query_id": ""}),
        ("databricks_query_execute", {"statement": " ", "warehouse_id": "wh"}),
        ("databricks_query_execute", {"statement": "SELECT 1", "warehouse_id": " "}),
        ("databricks_notebook_get", {"path": ""}),
        ("databricks_permissions_get", {"resource_type": "jobs", "resource_id": ""}),
        ("databricks_genie_ask", {"question": "  "}),
        ("databricks_pipeline_events_list", {"pipeline_id": " "}),
    ],
)
def test_blank_input_is_rejected_with_what_to_pass(tools, name: str, kwargs: dict) -> None:
    out = _call(tools, name, **kwargs)
    assert out.startswith("[ERROR]")
    assert "must not be empty" in out


@pytest.mark.parametrize(
    ("name", "kwargs", "bounds"),
    [
        ("databricks_job_runs_list", {"limit": 0}, "between 1 and 100"),
        ("databricks_job_runs_list", {"limit": 101}, "between 1 and 100"),
        ("databricks_warehouse_list", {"limit": 501}, "between 1 and 500"),
        ("databricks_notebook_list", {"limit": 0}, "between 1 and 500"),
        ("databricks_query_history_list", {"limit": 101}, "between 1 and 100"),
        ("databricks_query_history_list", {"hours_back": 721}, "between 1 and 720"),
        ("databricks_pipeline_events_list", {"pipeline_id": "p", "limit": 101}, "between 1 and 100"),
        ("databricks_query_execute", {"statement": "SELECT 1", "warehouse_id": "wh", "row_limit": 1001}, "1 and 1000"),
    ],
)
def test_out_of_range_numbers_are_rejected_not_clamped(tools, name: str, kwargs: dict, bounds: str) -> None:
    out = _call(tools, name, **kwargs)
    assert out.startswith("[ERROR]")
    assert bounds in out


@pytest.mark.parametrize(
    ("name", "kwargs", "module", "target", "expected_args", "expected_kwargs"),
    [
        (
            "databricks_run_get",
            {"run_id_or_url": "https://h/jobs/1/runs/42"},
            "run_get",
            "fetch_run_markdown",
            ("42",),
            {},
        ),
        (
            "databricks_run_output_get",
            {"run_id_or_url": "42", "task_key": " etl "},
            "run_output_get",
            "fetch_run_output_markdown",
            ("42",),
            {"task_key": "etl"},
        ),
        ("databricks_job_get", {"job_id_or_url": "https://h/#job/7"}, "job_get", "fetch_job_markdown", ("7",), {}),
        (
            "databricks_job_runs_list",
            {"limit": 5},
            "job_runs_list",
            "fetch_job_runs_markdown",
            (None,),
            {"limit": 5, "active_only": False, "start_time_from": None, "start_time_to": None},
        ),
        (
            "databricks_job_runs_list",
            {"job_id_or_url": "7", "started_after": "2026-11-01", "started_before": "2026-11-02T00:00:00+01:00"},
            "job_runs_list",
            "fetch_job_runs_markdown",
            ("7",),
            {
                "limit": 20,
                "active_only": False,
                "start_time_from": 1_793_491_200_000,
                "start_time_to": 1_793_574_000_000,
            },
        ),
        ("databricks_job_run_now", {"job_id_or_url": "7"}, "job_run_now", "run_job_now", ("7",), {}),
        ("databricks_run_cancel", {"run_id_or_url": "42"}, "run_cancel", "cancel_run", ("42",), {}),
        (
            "databricks_cluster_get",
            {"cluster_id_or_url": "https://h/compute/clusters/0123-abc?o=1"},
            "cluster_get",
            "fetch_cluster_markdown",
            ("0123-abc",),
            {},
        ),
        ("databricks_cluster_start", {"cluster_id_or_url": "c1"}, "cluster_start", "start_cluster", ("c1",), {}),
        (
            "databricks_cluster_terminate",
            {"cluster_id_or_url": "c1"},
            "cluster_terminate",
            "terminate_cluster",
            ("c1",),
            {},
        ),
        ("databricks_warehouse_list", {"limit": 10}, "warehouse_list", "list_warehouses_markdown", (), {"limit": 10}),
        (
            "databricks_warehouse_get",
            {"warehouse_id_or_url": "abc"},
            "warehouse_get",
            "fetch_warehouse_markdown",
            ("abc",),
            {},
        ),
        (
            "databricks_query_history_list",
            {"status": "FAILED", "warehouse_id": " wh "},
            "query_history_list",
            "query_history_markdown",
            (),
            {
                "query_id_or_url": None,
                "warehouse_id": "wh",
                "status": "FAILED",
                "hours_back": 24,
                "limit": 25,
                "end_time_ms": None,
            },
        ),
        (
            "databricks_query_history_list",
            {"started_before": "2026-10-15T00:00:00Z", "hours_back": 48},
            "query_history_list",
            "query_history_markdown",
            (),
            {
                "query_id_or_url": None,
                "warehouse_id": None,
                "status": None,
                "hours_back": 48,
                "limit": 25,
                "end_time_ms": 1_792_022_400_000,
            },
        ),
        (
            "databricks_pipeline_events_list",
            {"pipeline_id": " p1 ", "level": "WARN", "limit": 5},
            "pipeline_events_list",
            "fetch_pipeline_events_markdown",
            ("p1",),
            {"level": "WARN", "limit": 5},
        ),
        (
            "databricks_query_get",
            {"query_id": "https://h/sql/queries/abc-123"},
            "query_get",
            "fetch_saved_query_markdown",
            ("abc-123",),
            {},
        ),
        (
            "databricks_notebook_list",
            {"path": " /Repos/x ", "recursive": True},
            "notebook_list",
            "list_workspace_notebooks_markdown",
            ("/Repos/x",),
            {"recursive": True, "limit": 50},
        ),
        (
            "databricks_notebook_get",
            {"path": " /Repos/x/etl "},
            "notebook_get",
            "fetch_notebook_markdown",
            ("/Repos/x/etl",),
            {"start_line": 1},
        ),
        (
            "databricks_permissions_get",
            {"resource_type": "warehouses", "resource_id": "abc"},
            "permissions_get",
            "get_permissions_markdown",
            ("warehouses", "abc"),
            {},
        ),
    ],
)
def test_tool_calls_its_backend_with_normalised_arguments(
    tools, name: str, kwargs: dict, module: str, target: str, expected_args: tuple, expected_kwargs: dict
) -> None:
    with patch.object(submodule(f"databricks_{module}.py"), target, return_value="# ok") as backend:
        assert _call(tools, name, **kwargs) == "# ok"
    backend.assert_called_once_with(*expected_args, **expected_kwargs)


def test_query_execute_passes_the_session_and_resolves_the_poll_timeout(tools) -> None:
    mod = submodule("databricks_query_execute.py")
    with patch.object(mod, "execute_statement_markdown", return_value="ok") as backend:
        _call(tools, "databricks_query_execute", statement=" SELECT 1 ", warehouse_id="wh", schema_name="s")
    backend.assert_called_once_with("SELECT 1", "wh", catalog=None, schema="s", row_limit=200, poll_timeout_seconds=150)

    with (
        patch.object(mod, "execute_statement_markdown", return_value="ok") as backend,
        patch.dict("os.environ", {"DATABRICKS_QUERY_EXECUTE_REQUEST_TIMEOUT": "42"}),
    ):
        _call(tools, "databricks_query_execute", statement="SELECT 1", warehouse_id="wh")
        assert backend.call_args.kwargs["poll_timeout_seconds"] == 42.0
        _call(tools, "databricks_query_execute", statement="SELECT 1", warehouse_id="wh", poll_timeout_seconds=7)
        assert backend.call_args.kwargs["poll_timeout_seconds"] == 7


def test_genie_ask_resolves_conversation_and_timeout(tools) -> None:
    mod = submodule("databricks_genie_ask.py")
    with patch.object(mod, "ask_genie_markdown", return_value="ok") as backend:
        _call(tools, "databricks_genie_ask", question=" q ", conversation_id=" c1 ")
    backend.assert_called_once_with("q", conversation_id="c1", poll_timeout_seconds=300.0)

    with (
        patch.object(mod, "ask_genie_markdown", return_value="ok") as backend,
        patch.dict("os.environ", {"DATABRICKS_GENIE_ASK_REQUEST_TIMEOUT": "33"}),
    ):
        _call(tools, "databricks_genie_ask", question="q")
        assert backend.call_args.kwargs["poll_timeout_seconds"] == 33.0
        _call(tools, "databricks_genie_ask", question="q", poll_timeout_seconds=7)
        assert backend.call_args.kwargs["poll_timeout_seconds"] == 7


def test_backend_failures_become_error_text_that_keeps_the_hint(tools) -> None:
    error = IntegrationError("genie mcp: HTTP 403", hint="Enable the 'Managed MCP Servers' preview")
    with patch.object(submodule("databricks_genie_ask.py"), "ask_genie_markdown", side_effect=error):
        out = _call(tools, "databricks_genie_ask", question="q")
    assert out.startswith("[ERROR]")
    assert "Managed MCP Servers" in out


@pytest.mark.parametrize("seconds", [0, -1, 901, 1e9])
def test_poll_timeouts_outside_one_to_900_seconds_are_rejected(tools, seconds: float) -> None:
    """0 or a negative value cancels a statement at once; a huge one blocks the agent turn for hours."""
    execute = _call(
        tools, "databricks_query_execute", statement="SELECT 1", warehouse_id="wh", poll_timeout_seconds=seconds
    )
    genie = _call(tools, "databricks_genie_ask", question="q", poll_timeout_seconds=seconds)
    for out in (execute, genie):
        assert out.startswith("[ERROR]")
        assert "between 1 and 900" in out


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("databricks_job_runs_list", {"started_after": "yesterday"}),
        ("databricks_job_runs_list", {"started_before": "11/01/2026"}),
        ("databricks_query_history_list", {"started_before": "last week"}),
    ],
)
def test_unparseable_times_say_which_format_to_use(tools, name: str, kwargs: dict) -> None:
    out = _call(tools, name, **kwargs)
    assert out.startswith("[ERROR]")
    assert "ISO-8601" in out


def test_notebook_start_line_must_be_positive(tools) -> None:
    out = _call(tools, "databricks_notebook_get", path="/Repos/x", start_line=0)
    assert out.startswith("[ERROR]")
    assert "start_line" in out


def test_oversized_output_is_cut_and_says_how_to_ask_for_less(tools) -> None:
    """Regression: results were only capped at 500 KB (about 165k tokens), far past a tool-result budget."""
    with patch.object(submodule("databricks_run_get.py"), "fetch_run_markdown", return_value="x" * 200_000):
        out = _call(tools, "databricks_run_get", run_id_or_url="1")
    assert len(out) < 76_000 + 400
    assert "[NOTE] Output cut at 75000 of 200000 characters" in out
    assert "OUTPUT TRUNCATED" not in out
    assert "ask for less" in out
