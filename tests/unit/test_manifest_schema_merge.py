"""Tests for agent schema property merging in discovery."""

from __future__ import annotations

from pathlib import Path

from abt.artifacts.discovery import AgentDiscovery
from abt.testing.schema_loader import load_agent_schemas


def _write_agent(path: Path, *, description: str = "desc", model_id: str | None = None) -> None:
    fm = ["---", f"description: {description}"]
    if model_id is not None:
        fm.append(f"model_id: {model_id}")
    fm.extend(["---", "", "You are helpful."])
    path.write_text("\n".join(fm), encoding="utf-8")


def test_discovery_merges_schema_property_overrides(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    _write_agent(agents / "leaf.md", description="leaf default", model_id="m-default")
    (agents / "schema.yaml").write_text(
        "agents:\n  - name: leaf\n    description: leaf schema\n    model_id: m-schema\n    temperature: 0.7\n",
        encoding="utf-8",
    )
    found = AgentDiscovery(agents_dir=agents, base_dir=tmp_path).discover()
    assert found["leaf"].description == "leaf schema"
    assert found["leaf"].model_id == "m-schema"
    assert found["leaf"].temperature == 0.7


def test_discovery_schema_agent_not_in_manifest_is_skipped(tmp_path: Path) -> None:
    """Schema entries for agents absent from the compiled set are silently skipped.

    This lets ``abt test -a leaf`` (selective compile) use a schema.yaml that
    covers the whole project without failing because other agents are not compiled.
    """
    agents = tmp_path / "agents"
    agents.mkdir()
    _write_agent(agents / "leaf.md")
    (agents / "schema.yaml").write_text(
        "agents:\n  - name: leaf\n    description: leaf schema\n  - name: missing\n    description: only-in-schema\n",
        encoding="utf-8",
    )
    found = AgentDiscovery(agents_dir=agents, base_dir=tmp_path).discover()
    assert found["leaf"].description == "leaf schema"
    assert "missing" not in found


def test_load_agent_schemas_skips_non_mapping_yaml_root(tmp_path: Path) -> None:
    """List (or other non-mapping) YAML under ``agents/`` must not break discovery."""
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "list_only.yaml").write_text("- item1\n- item2\n", encoding="utf-8")
    (agents / "schema.yaml").write_text(
        "agents:\n  - name: leaf\n    description: ok\n",
        encoding="utf-8",
    )
    result = load_agent_schemas(agents)
    assert result.property_overrides == {"leaf": {"description": "ok"}}
    assert result.suites == []
