"""Negative compile-time tests for DAG validation (no agent ``type`` rules)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts import compile_manifest
from abt.exceptions import ManifestError


def _write_agent(agents: Path, filename: str, frontmatter: dict, body: str = "body") -> None:
    (agents / filename).write_text("---\n" + yaml.safe_dump(frontmatter, sort_keys=False) + "---\n\n" + body + "\n")


def test_compile_rejects_unknown_dependency(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    _write_agent(
        agents,
        "bad.md",
        {"description": "b", "name": "bad", "tools": [], "subagents": ["missing"]},
    )
    with pytest.raises(ManifestError, match="unknown agent"):
        compile_manifest(tmp_path)


def test_compile_rejects_cycle(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    _write_agent(agents, "a.md", {"description": "a", "name": "a", "tools": [], "subagents": ["b"]})
    _write_agent(agents, "b.md", {"description": "b", "name": "b", "tools": [], "subagents": ["a"]})
    with pytest.raises(ManifestError, match="cycle"):
        compile_manifest(tmp_path)
