"""Tests for CLI project root discovery.

Regression: ``--project-root .`` from ``agents/`` must not treat ``agents/`` as
the project root — otherwise ``target/context/`` is created under
``agents/`` instead of the real project.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.cli._logging import _resolve_workspace_base
from abt.cli.project_root import resolve_cli_project_root
from abt.project import ProjectContext


def test_resolve_cli_project_root_explicit_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    sub = tmp_path / "nested"
    sub.mkdir()
    (sub / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    out = resolve_cli_project_root("nested")
    assert out == sub.resolve()


def test_resolve_cli_project_root_default_dot_walks_up_to_abt_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.chdir(agents)
    out = resolve_cli_project_root(".")
    assert out == tmp_path.resolve()


def test_resolve_cli_project_root_default_dot_no_yaml_uses_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    out = resolve_cli_project_root(".")
    assert out == tmp_path.resolve()


def test_project_context_run_results_stays_under_project_not_agents_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolved root from ``agents/`` cwd must put run_results under project ``target/``."""
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.chdir(agents)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    root = resolve_cli_project_root(".")
    ctx = ProjectContext.from_root(root)

    assert root == tmp_path.resolve()
    assert ctx.project_root == tmp_path.resolve()
    assert ctx.agents_dir == agents.resolve()
    assert ctx.run_results_dir == (tmp_path / "target" / "run_results").resolve()


def test_resolve_workspace_base_from_agents_subdir_points_at_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Log capture base must match discovered project root (not ``agents/``)."""
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    monkeypatch.chdir(tmp_path / "agents")
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    base = _resolve_workspace_base(".", None)
    assert base == tmp_path.resolve()


def test_resolve_cli_project_root_default_dot_finds_abt_yaml_in_grandparent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "abt.yaml").write_text("x: 1\n", encoding="utf-8")
    deep = tmp_path / "agents" / "nested"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)
    assert resolve_cli_project_root(".") == tmp_path.resolve()
