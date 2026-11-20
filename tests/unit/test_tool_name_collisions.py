"""Compile fails when an MCP tool would reach the model under the same name as another of the agent's tools."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from abt.artifacts.compile_workflow.phase_mcp_validation import check_tool_name_collisions
from abt.exceptions import DuplicateToolNameError

SOURCES = ["montecarlo", "github", "gitlab"]
# ``gh__search_code`` binds the package tool ``search_code``; ``gh__*`` binds all of them.
PACKAGES = SimpleNamespace(
    catalogs={"gh": object()},
    expand_spec=lambda spec: SimpleNamespace(
        registry_tools={"gh__search_code": ["search_code"], "gh__*": ["search_code", "pr_view"]}.get(spec, [])
    ),
)


def _check(specs: list, discovered: dict | None = None) -> None:
    check_tool_name_collisions({"analyst": specs}, SOURCES, discovered or {}, package_tools=PACKAGES)


@pytest.mark.parametrize(
    ("specs", "discovered", "names"),
    [
        (
            ["get_asset_lineage", "montecarlo__getAssetLineage"],
            None,
            "'get_asset_lineage' and 'montecarlo__getAssetLineage'",
        ),
        (["github__search_code", "gitlab__search_code"], None, "'github__search_code' and 'gitlab__search_code'"),
        (["gh__search_code", "github__search_code"], None, "'gh__search_code' and 'github__search_code'"),
        (["gh__*", "github__searchCode"], None, "'gh__*' and 'github__searchCode'"),
        (
            ["montecarlo__*", "get_asset_lineage"],
            {"montecarlo": [{"name": "get_alerts"}, {"name": "get_asset_lineage"}]},
            "'get_asset_lineage' and 'montecarlo__get_asset_lineage'",
        ),
    ],
    ids=["local-vs-mcp-respelled", "mcp-vs-mcp", "package-vs-mcp", "package-wildcard", "mcp-wildcard-discovered"],
)
def test_collision_fails_compile_naming_both_specs(specs: list, discovered: dict | None, names: str) -> None:
    with pytest.raises(DuplicateToolNameError, match=re.escape(f"analyst: {names}")) as exc:
        _check(specs, discovered)
    assert exc.value.code == "E_DUPLICATE_TOOL_NAME"


@pytest.mark.parametrize(
    "specs",
    [
        ["get_asset_lineage", "montecarlo__get_alerts"],  # different names
        ["montecarlo__getAlerts", "montecarlo__get_alerts"],  # one server tool, two spellings
        ["search_code", "gh__search_code"],  # same registry tool
        ["get_x", "getX"],  # two local tools: exact names differ, no MCP involved
        ["montecarlo__*", "get_asset_lineage"],  # wildcard with nothing discovered (offline compile)
        ["unknown__get_alerts", "get_alerts"],  # not an MCP source or package
        [{"not": "a spec"}, "get_alerts"],
    ],
)
def test_no_collision_passes(specs: list) -> None:
    _check(specs)


def test_problems_from_every_agent_are_reported_together() -> None:
    agents = {"a": ["github__search_code", "gitlab__search_code"], "b": ["x", "montecarlo__X"], "c": ["x"]}
    with pytest.raises(DuplicateToolNameError, match="a: .*; b: 'montecarlo__X' and 'x'"):
        check_tool_name_collisions(agents, SOURCES, {})


@pytest.mark.usefixtures("mcp_registry_isolated")
def test_compile_fails_on_collision_without_contacting_the_server(tmp_path) -> None:
    """Default (offline) compile: the check runs from the spec names alone."""
    import json

    import yaml

    from abt.artifacts import compile_manifest

    (tmp_path / "mcps").mkdir()
    (tmp_path / "mcps" / "montecarlo.json").write_text(json.dumps({"type": "http", "url": "https://example.invalid"}))
    (tmp_path / "agents").mkdir()
    fm = {"description": "d", "tools": ["get_asset_lineage", "montecarlo__getAssetLineage"]}
    (tmp_path / "agents" / "analyst.md").write_text(f"---\n{yaml.safe_dump(fm)}---\n\nInvestigate.")

    with pytest.raises(DuplicateToolNameError, match="analyst: 'get_asset_lineage' and 'montecarlo__getAssetLineage'"):
        compile_manifest(tmp_path)
