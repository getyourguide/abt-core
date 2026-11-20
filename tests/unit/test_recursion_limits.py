"""Tests for LangGraph recursion_limit resolution (abt.yaml, agent-scoped config, subagent overrides)."""

from __future__ import annotations

from pathlib import Path

from abt.project import ProjectConfig, clear_abt_yaml_cache


def test_project_config_reads_recursion_limit_from_abt_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  recursion_limit: 200\n  default_subagent_recursion_limit: 72\n",
        encoding="utf-8",
    )
    clear_abt_yaml_cache()
    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert pc.recursion_limit == 200
    assert pc.default_subagent_recursion_limit == 72


def test_project_config_recursion_limits_optional_when_absent(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config:\n  min_offload_chars: 100\n", encoding="utf-8")
    clear_abt_yaml_cache()
    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert pc.recursion_limit is None
    assert pc.default_subagent_recursion_limit is None


def test_graph_recursion_limit_reads_abt_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config:\n  recursion_limit: 222\n", encoding="utf-8")
    clear_abt_yaml_cache()
    from abt.runtime.effective_config import ConfigResolver

    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert ConfigResolver(project_config=pc).resolve_graph_recursion_limit() == 222


def test_graph_recursion_limit_falls_back_to_default_without_yaml(tmp_path: Path) -> None:
    clear_abt_yaml_cache()
    from abt.runtime.effective_config import ConfigResolver

    root = tmp_path / "no_yaml_here"
    root.mkdir()
    assert ConfigResolver(project_root=root).resolve_graph_recursion_limit() == 150


def test_agent_scoped_config_recursion_limit_beats_project(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  recursion_limit: 100\nagents:\n  x:\n    config:\n      recursion_limit: 42\n",
        encoding="utf-8",
    )
    clear_abt_yaml_cache()
    from abt.runtime.agent_node import AgentNode
    from abt.runtime.effective_config import resolve_top_level_agent_recursion_limit

    def node(name: str) -> AgentNode:
        return AgentNode(
            name=name, description="d", system_prompt="p", agent_dir=tmp_path, source_path=tmp_path / f"{name}.md"
        )

    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert resolve_top_level_agent_recursion_limit(node=node("x"), project_config=pc) == 42
    assert resolve_top_level_agent_recursion_limit(node=node("y"), project_config=pc) == 100


def test_frontmatter_recursion_limit_beats_agent_scoped_config_and_project(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  recursion_limit: 100\nagents:\n  x:\n    config:\n      recursion_limit: 42\n",
        encoding="utf-8",
    )
    clear_abt_yaml_cache()
    from abt.runtime.agent_node import AgentNode
    from abt.runtime.effective_config import resolve_top_level_agent_recursion_limit

    node = AgentNode(
        name="x",
        description="d",
        system_prompt="p",
        agent_dir=tmp_path,
        source_path=tmp_path / "x.md",
        recursion_limit=7,
    )
    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert resolve_top_level_agent_recursion_limit(node=node, project_config=pc) == 7


def test_resolve_subagent_recursion_limit_explicit_wins(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config:\n  default_subagent_recursion_limit: 50\n", encoding="utf-8")
    clear_abt_yaml_cache()
    from abt.runtime.effective_config import resolve_subagent_recursion_limit

    assert resolve_subagent_recursion_limit(explicit_limit=33, project_root=tmp_path) == 33


def test_resolve_subagent_recursion_limit_uses_yaml_default(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config:\n  default_subagent_recursion_limit: 61\n", encoding="utf-8")
    clear_abt_yaml_cache()
    from abt.runtime.effective_config import resolve_subagent_recursion_limit

    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert resolve_subagent_recursion_limit(explicit_limit=None, project_config=pc) == 61


def test_resolve_subagent_recursion_limit_heuristic_when_unset(tmp_path: Path) -> None:
    clear_abt_yaml_cache()
    from abt.runtime.effective_config import resolve_subagent_recursion_limit

    root = tmp_path / "empty"
    root.mkdir()
    # effective graph = 150 → min(150-10, 120) = 120, max(25, 120) = 120 (hard cap 120)
    assert resolve_subagent_recursion_limit(explicit_limit=None, project_root=root) == 120
