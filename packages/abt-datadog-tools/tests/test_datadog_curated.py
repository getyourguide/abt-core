"""Tests for the curated tools: input validation and the schema the model sees."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from conftest import GOOD_CREDS, dispatch, find_submodule, load_datadog_tools, run, use_profile


@pytest.fixture(autouse=True)
def _load():
    load_datadog_tools()
    find_submodule("_spec.py").domain_spec.cache_clear()
    find_submodule("_spec.py").domain_names.cache_clear()


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("datadog_logs_search", {"query": "x", "limit": 0}),
        ("datadog_logs_search", {"query": "x", "limit": 101}),
        ("datadog_logs_aggregate", {"query": "x", "limit": 101}),
        ("datadog_monitors_search", {"per_page": 0}),
        ("datadog_monitors_search", {"per_page": 51}),
        ("datadog_traces_search", {"limit": 101}),
        ("datadog_incidents_list", {"limit": 101}),
    ],
)
@patch("abt.packages.cli_runner.run_capped")
def test_curated_tool_rejects_out_of_range_limit_without_calling_pup(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, tool_name: str, arguments: dict
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = getattr(tools, tool_name).invoke(arguments)

    assert out.startswith("[ERROR]")
    assert "must be between" in out
    mock_run.assert_not_called()


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("datadog_logs_search", {"query": ""}),
        ("datadog_logs_search", {"query": "   "}),
        ("datadog_logs_aggregate", {"query": ""}),
        ("datadog_metrics_query", {"query": ""}),
    ],
)
@patch("abt.packages.cli_runner.run_capped")
def test_curated_tool_rejects_a_blank_query_with_a_hint(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, tool_name: str, arguments: dict
) -> None:
    """A blank query is rejected up front with a hint, not passed on as a pup usage error."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = getattr(tools, tool_name).invoke(arguments)

    assert out.startswith("[ERROR] query must not be empty.")
    mock_run.assert_not_called()


def test_every_curated_tool_has_schema_level_parameter_descriptions() -> None:
    """Parameter descriptions must reach the tool schema the model sees, not just the prose description."""
    tools = load_datadog_tools()
    for name in tools.__all__:
        tool = getattr(tools, name)
        props = tool.args_schema.model_json_schema()["properties"]
        missing = [p for p, spec in props.items() if not spec.get("description")]
        assert not missing, f"{name}: parameters without a description: {missing}"
        assert len(tool.description) > 200, f"{name}: description too thin for a model to choose it"


def test_tool_names_carry_the_service_prefix() -> None:
    tools = load_datadog_tools()

    assert all(name.startswith("datadog_") for name in tools.__all__)
