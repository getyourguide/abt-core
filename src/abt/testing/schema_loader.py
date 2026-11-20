"""Load schema YAML files from ``paths.agents``."""

from __future__ import annotations

from pathlib import Path

import yaml

from abt.testing.schema_models import AgentSchemaFile, AgentSchemaLoadResult


def load_agent_schemas(
    agents_dir: Path,
    *,
    agent_filter: set[str] | None = None,
) -> AgentSchemaLoadResult:
    """Parse ``agents/**/*.yaml`` as schema files with top-level ``agents:``.

    Files that do not contain an ``agents`` key are ignored to avoid breaking
    repositories that keep other YAML metadata under ``agents/``. Non-mapping
    document roots (for example a YAML list) are skipped the same way.
    """
    if not agents_dir.is_dir():
        return AgentSchemaLoadResult(property_overrides={}, suites=[])

    property_overrides: dict[str, dict] = {}
    activates_additions: dict[str, list] = {}
    suites = []
    source_by_agent: dict[str, Path] = {}

    for path in sorted(agents_dir.rglob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
        if raw is None:
            continue
        if not isinstance(raw, dict):
            continue
        if "agents" not in raw:
            continue
        try:
            schema_file = AgentSchemaFile.model_validate(raw)
        except Exception as exc:
            raise ValueError(f"Invalid agent schema file in {path}: {exc}") from exc

        for entry in schema_file.agents:
            if entry.name in source_by_agent:
                first = source_by_agent[entry.name]
                raise ValueError(
                    f"Duplicate schema entry for agent {entry.name!r}: {path} (already defined in {first})"
                )
            source_by_agent[entry.name] = path
            overrides = entry.property_overrides()
            if overrides:
                property_overrides[entry.name] = overrides
            if entry.activates is not None:
                activates_additions[entry.name] = entry.activates
            if agent_filter is not None and entry.name not in agent_filter:
                continue
            suite = entry.to_test_suite()
            if suite is not None:
                suites.append(suite)

    return AgentSchemaLoadResult(
        property_overrides=property_overrides,
        suites=suites,
        activates_additions=activates_additions,
    )


__all__ = ["load_agent_schemas"]
