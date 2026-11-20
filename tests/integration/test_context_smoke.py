"""Integration smoke: compile tests/fixtures/stress_project with context/."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest

pytestmark = pytest.mark.integration


def test_type_smoke_project_compiles_with_context() -> None:
    root = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"
    m = compile_manifest(root)
    names = {c.name for c in m.contexts}
    assert "smoke_note" in names
    assert "stg-simple" in m.agents
    assert "--- context: smoke_note ---" in m.agents["stg-simple"].system_prompt
