"""Tests for workflow tags_inherit resolution (abt.yaml / env precedence cascade)."""

from __future__ import annotations

from abt.project import ProjectConfig
from abt.runtime.effective_config import resolve_workflow_tags_inherit


def test_tags_inherit_env_wins_over_project(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_WORKFLOW_TAGS_INHERIT", "true")
    pc = ProjectConfig(workflows={"defaults": {"tags_inherit": False}})
    assert resolve_workflow_tags_inherit(project_root=tmp_path, project_config=pc) is True


def test_tags_inherit_env_wins_over_default(tmp_path, monkeypatch):
    monkeypatch.setenv("ABT_WORKFLOW_TAGS_INHERIT", "false")
    assert resolve_workflow_tags_inherit(project_root=tmp_path, project_config=None) is False


def test_tags_inherit_defaults_to_true(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_WORKFLOW_TAGS_INHERIT", raising=False)
    assert resolve_workflow_tags_inherit(project_root=tmp_path, project_config=None) is True


def test_tags_inherit_project_used_when_env_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_WORKFLOW_TAGS_INHERIT", raising=False)
    pc = ProjectConfig(workflows={"defaults": {"tags_inherit": False}})
    assert resolve_workflow_tags_inherit(project_root=tmp_path, project_config=pc) is False


def test_tags_inherit_quoted_string_false_is_not_truthy(tmp_path, monkeypatch):
    """A quoted ``"false"`` in abt.yaml must not become ``True`` via a naive ``bool()`` cast."""
    monkeypatch.delenv("ABT_WORKFLOW_TAGS_INHERIT", raising=False)
    pc = ProjectConfig(workflows={"defaults": {"tags_inherit": "false"}})
    assert resolve_workflow_tags_inherit(project_root=tmp_path, project_config=pc) is False
