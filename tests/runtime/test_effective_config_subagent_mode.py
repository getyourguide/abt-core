"""Tests for subagent dispatch mode resolution (sync/async precedence cascade)."""

from __future__ import annotations

from abt.project import ProjectConfig
from abt.runtime.effective_config import resolve_subagent_mode


def test_subagent_mode_explicit_wins_over_project_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_SUBAGENTS_MODE", "async")
    pc = ProjectConfig(subagents={"defaults": {"mode": "sync"}})
    assert resolve_subagent_mode(explicit_mode="async", project_root=tmp_path, project_config=pc) == "async"


def test_subagent_mode_env_wins_over_project(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_SUBAGENTS_MODE", "sync")
    pc = ProjectConfig(subagents={"defaults": {"mode": "async"}})
    assert resolve_subagent_mode(explicit_mode=None, project_root=tmp_path, project_config=pc) == "sync"
    monkeypatch.delenv("ABT_SUBAGENTS_MODE")
    from abt.infra.config.settings import reset_settings

    reset_settings()
    assert resolve_subagent_mode(explicit_mode=None, project_root=tmp_path, project_config=pc) == "async"


def test_subagent_mode_env_wins_over_default(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_SUBAGENTS_MODE", "async")
    assert resolve_subagent_mode(explicit_mode=None, project_root=tmp_path, project_config=None) == "async"


def test_subagent_mode_defaults_to_sync(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    assert resolve_subagent_mode(explicit_mode=None, project_root=tmp_path, project_config=None) == "sync"


def test_subagent_mode_explicit_async_opts_into_background_dispatch(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    assert resolve_subagent_mode(explicit_mode="async", project_root=tmp_path, project_config=None) == "async"


def test_subagent_mode_invalid_value_falls_back_to_sync(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    pc = ProjectConfig(subagents={"defaults": {"mode": "bogus"}})
    assert resolve_subagent_mode(explicit_mode=None, project_root=tmp_path, project_config=pc) == "sync"


def test_subagent_mode_fork_is_a_valid_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    assert resolve_subagent_mode(explicit_mode=" Fork ", project_root=tmp_path, project_config=None) == "fork"


def test_subagent_mode_fork_from_project_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    pc = ProjectConfig(subagents={"defaults": {"mode": "fork"}})
    assert resolve_subagent_mode(explicit_mode=None, project_root=tmp_path, project_config=pc) == "fork"
