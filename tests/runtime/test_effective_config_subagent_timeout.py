"""Tests for background subagent hard-timeout resolution (precedence cascade)."""

from __future__ import annotations

from abt.project import ProjectConfig
from abt.runtime.effective_config import resolve_subagent_timeout_seconds


def test_subagent_timeout_env_wins_over_project(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_SUBAGENTS_TIMEOUT_SECONDS", "60")
    pc = ProjectConfig(subagents={"defaults": {"timeout_seconds": 30}})
    assert resolve_subagent_timeout_seconds(project_root=tmp_path, project_config=pc) == 60.0


def test_subagent_timeout_env_wins_over_default(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_SUBAGENTS_TIMEOUT_SECONDS", "120")
    assert resolve_subagent_timeout_seconds(project_root=tmp_path, project_config=None) == 120.0


def test_subagent_timeout_defaults_to_900(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_TIMEOUT_SECONDS", raising=False)
    assert resolve_subagent_timeout_seconds(project_root=tmp_path, project_config=None) == 900.0


def test_subagent_timeout_invalid_value_falls_back_to_900(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_TIMEOUT_SECONDS", raising=False)
    pc = ProjectConfig(subagents={"defaults": {"timeout_seconds": "bogus"}})
    assert resolve_subagent_timeout_seconds(project_root=tmp_path, project_config=pc) == 900.0


def test_subagent_timeout_non_positive_value_falls_back_to_900(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_SUBAGENTS_TIMEOUT_SECONDS", raising=False)
    pc = ProjectConfig(subagents={"defaults": {"timeout_seconds": 0}})
    assert resolve_subagent_timeout_seconds(project_root=tmp_path, project_config=pc) == 900.0
