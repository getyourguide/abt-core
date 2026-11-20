"""Unit tests for tool spec classification."""

from __future__ import annotations

from abt.packages.tool_specs import classify_tool_specs


def test_classify_routes_package_shorthand() -> None:
    py, pkg, mcp = classify_tool_specs(
        ["local_tool", "databricks__job_get", "github__search_code"],
        package_shorthands=frozenset({"databricks"}),
    )
    assert py == ["local_tool"]
    assert pkg == ["databricks__job_get"]
    assert mcp == ["github__search_code"]
