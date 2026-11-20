"""Baseline integration checks for type smoke fixture."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.mark.integration
def test_type_smoke_project_compiles(type_smoke_manifest) -> None:
    manifest = type_smoke_manifest
    agents_dir = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project" / "agents"
    assert len(manifest.agents) == len(list(agents_dir.glob("*.md")))
    assert manifest.agents["contract-smoke-leaf"].output_schema == "smoke_answer.SmokeAnswer"
    assert "deleg-smoke-leaf" in manifest.agents
    assert "contract-seq-leaf" in manifest.parent_map["contract-seq-head"]
    assert manifest.parent_map["quad-smoke-head-deepagent"] == [
        "quad-smoke-1",
        "quad-smoke-2",
        "quad-smoke-3",
        "quad-smoke-4",
    ]
    assert set(manifest.parent_map["par-smoke-head-acc"]) == {"par-smoke-leaf-a", "par-smoke-leaf-b"}


@pytest.mark.integration
def test_type_smoke_agent_system_prompts_contain_expected_markers(type_smoke_manifest) -> None:
    """Regression on compiled agent bodies (not ``manifest.prompts`` / ``prompts/*.md``)."""
    manifest = type_smoke_manifest
    assert "sequential upstream" in manifest.agents["model-chain"].system_prompt
    assert "delegation" in manifest.agents["stg-mixed"].system_prompt
    assert "Monte Carlo" in manifest.agents["source-mc"].system_prompt


@pytest.mark.integration
def test_type_smoke_parent_map(type_smoke_manifest) -> None:
    manifest = type_smoke_manifest
    assert "model-leaf" in manifest.parent_map["model-chain"]
    assert "source-mc" in manifest.parent_map["stg-with-source"]
    assert set(manifest.parent_map["stg-mixed"]) >= {"model-leaf", "source-mc"}
