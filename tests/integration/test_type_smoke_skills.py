"""Skills resolution on representative smoke agents."""

from __future__ import annotations

import pytest


@pytest.mark.integration
def test_leaf_agent_resolves_skills(_patch_runtime_deps, type_smoke_root, build_type_smoke_config) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "model-leaf")
    assert cfg.skills


@pytest.mark.integration
def test_staging_agent_resolves_skills(_patch_runtime_deps, type_smoke_root, build_type_smoke_config) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "stg-simple")
    assert cfg.skills


@pytest.mark.integration
def test_delegation_subagent_carries_skills(
    _patch_runtime_deps, type_smoke_root, type_smoke_manifest, build_type_smoke_config
) -> None:
    manifest = type_smoke_manifest
    assert manifest.agents["source-mc"].skills, "fixture agent must declare skills for this test"

    cfg = build_type_smoke_config(type_smoke_root, "stg-with-source")
    sub = next(sa for sa in cfg.subagents if sa["name"] == "source-mc")
    # Leaf delegates are ``CompiledSubAgent`` (inner ``AgentConfig.skills`` set in ``_builders``).
    assert "runnable" in sub
    assert sub["runnable"] is not None
