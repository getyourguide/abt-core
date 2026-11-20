"""Tests for the ``resolve_agent_config`` AgentConfig choke point."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.contracts.handlers import HandlerUseSiteRef
from abt.infra.config.settings import reset_settings
from abt.project import ProjectConfig, clear_abt_yaml_cache
from abt.runtime.agent_build.agent_config import resolve_agent_config
from abt.runtime.agent_node import AgentNode


@pytest.fixture(autouse=True)
def _reset():
    reset_settings()
    yield
    reset_settings()


def _node(tmp_path: Path, **overrides: object) -> AgentNode:
    base: dict[str, object] = {
        "name": "spec",
        "description": "d",
        "system_prompt": "prompt",
        "agent_dir": tmp_path,
        "source_path": tmp_path / "spec.md",
    }
    base.update(overrides)
    return AgentNode(**base)


def _common_kwargs(tmp_path: Path, node: AgentNode) -> dict[str, object]:
    return {
        "node": node,
        "system_prompt": node.system_prompt,
        "tools": [],
        "few_shots": [],
        "skills": [],
        "skill_allowlist": None,
        "recursion_limit": 48,
        "project_root": tmp_path,
        "project_config": ProjectConfig.from_abt_yaml(tmp_path),
        "project_confirmation": None,
        "project_tools": None,
        "project_general_purpose": None,
    }


def test_supervisor_gets_framework_default_middleware(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path)

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    assert cfg.middleware_declarations == [{"steering": {}}]


def test_agent_frontmatter_middleware_overrides_and_inherits_project(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  middleware:\n    - tool_retry:\n        max_retries: 5\n    - loop_detection:\n        warn_threshold: 10\n",
        encoding="utf-8",
    )
    clear_abt_yaml_cache()
    node = _node(tmp_path, middleware=[{"loop_detection": {"warn_threshold": 2}}])

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    names = [next(iter(e)) for e in cfg.middleware_declarations]
    assert "tool_retry" in names
    assert "loop_detection" in names
    ld = [e for e in cfg.middleware_declarations if "loop_detection" in e]
    assert ld[0]["loop_detection"]["warn_threshold"] == 2
    tr = [e for e in cfg.middleware_declarations if "tool_retry" in e]
    assert tr[0]["tool_retry"]["max_retries"] == 5


def test_project_middleware_used_as_base(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  middleware:\n    - compaction:\n        trigger: 90000\n",
        encoding="utf-8",
    )
    clear_abt_yaml_cache()
    node = _node(tmp_path)

    kwargs = _common_kwargs(tmp_path, node)
    kwargs["project_config"] = ProjectConfig.from_abt_yaml(tmp_path)
    cfg = resolve_agent_config(**kwargs, role="supervisor", name="head")

    names = [next(iter(e)) for e in cfg.middleware_declarations]
    assert "compaction" in names
    comp = [e for e in cfg.middleware_declarations if "compaction" in e]
    assert comp[0]["compaction"]["trigger"] == 90000


def test_empty_middleware_list_inherits_from_above(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path, middleware=[])

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    assert cfg.middleware_declarations == [{"steering": {}}]


def test_expose_fs_tools_leaf_default_false(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path)

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="leaf_subagent")

    assert cfg.expose_fs_tools is False


def test_expose_fs_tools_supervisor_default_true(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path)

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    assert cfg.expose_fs_tools is True


def test_expose_fs_tools_frontmatter_override(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path, expose_fs_tools=False)

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    assert cfg.expose_fs_tools is False


def test_supervisor_receives_lifecycle_handlers(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path)
    handler = HandlerUseSiteRef(class_name="Foo")

    cfg = resolve_agent_config(
        **_common_kwargs(tmp_path, node),
        role="supervisor",
        name="head",
        on_success=(handler,),
    )

    assert cfg.on_success == (handler,)


def test_leaf_subagent_does_not_receive_supervisor_handlers(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path)
    handler = HandlerUseSiteRef(class_name="Foo")

    cfg = resolve_agent_config(
        **_common_kwargs(tmp_path, node),
        role="leaf_subagent",
        on_success=(handler,),
    )

    assert cfg.on_success == ()


def test_resolve_agent_config_copies_meta_and_tags(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path, meta={"team": "growth", "owner": "jsmith"}, tags=["finance", "tier-1"])

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    assert cfg.meta == {"team": "growth", "owner": "jsmith"}
    assert cfg.tags == ["finance", "tier-1"]


def test_resolve_agent_config_defaults_meta_and_tags_empty(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _node(tmp_path)

    cfg = resolve_agent_config(**_common_kwargs(tmp_path, node), role="supervisor", name="head")

    assert cfg.meta == {}
    assert cfg.tags == []
