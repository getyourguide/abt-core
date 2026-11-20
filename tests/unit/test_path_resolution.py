"""Tests for PACKAGE_ROOT resolution (bundle vs monorepo checkout)."""

from __future__ import annotations

from pathlib import Path

from abt.infra.config.settings import Settings
from abt.infra.io.path_resolution import resolve_package_root


def test_explicit_package_root_wins(tmp_path: Path):
    custom = tmp_path / "custom_root"
    custom.mkdir()
    agent_dir = tmp_path / "unrelated_agent"
    agent_dir.mkdir()
    assert resolve_package_root(str(custom), agent_dir) == custom.absolute()


def test_bundle_layout_when_dot_agents_present(tmp_path: Path):
    """Deployed bundle has ``.agents/`` under the agent package root."""
    agent_dir = tmp_path / "bundled_agent"
    agent_dir.mkdir()
    (agent_dir / ".agents").mkdir()
    (agent_dir / ".agents" / "skills").mkdir()
    assert resolve_package_root(None, agent_dir) == agent_dir.absolute()


def test_bundle_layout_when_external_present(tmp_path: Path):
    agent_dir = tmp_path / "bundled_agent"
    agent_dir.mkdir()
    (agent_dir / "external").mkdir()
    assert resolve_package_root(None, agent_dir) == agent_dir.absolute()


def test_local_monorepo_when_dot_agents_absent(tmp_path: Path):
    """Checkout without local .agents falls back to repo root."""
    repo = tmp_path / "repo"
    repo.mkdir()
    agent_dir = repo / "agents" / "my_agent"
    agent_dir.mkdir(parents=True)
    assert resolve_package_root(None, agent_dir) == repo.absolute()


def test_abt_project_without_dot_agents_is_its_own_root(tmp_path: Path):
    """A project skilled only via ``paths.skills`` must not resolve two levels up."""
    project = tmp_path / "repo" / "agents" / "proj"
    project.mkdir(parents=True)
    (project / "abt.yaml").write_text("paths:\n  skills: [myskills]\n")
    assert resolve_package_root(None, project) == project.absolute()


def test_empty_string_package_root_falls_through_to_detection(tmp_path: Path):
    agent_dir = tmp_path / "bundled_agent"
    agent_dir.mkdir()
    (agent_dir / ".agents").mkdir()
    assert resolve_package_root("", agent_dir) == agent_dir.absolute()


def test_settings_reads_package_root_env(monkeypatch):
    monkeypatch.setenv("PACKAGE_ROOT", "/from/env")
    assert Settings().package_root == "/from/env"
