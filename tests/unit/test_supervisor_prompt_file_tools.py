"""Supervisor runtime prompt variant selection (file paths vs inline context)."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.project import clear_abt_yaml_cache
from abt.runtime.agent_build.builder import build_agent_config_from_node
from abt.runtime.agent_build.feature_settings import (
    select_system_prompt,
    supervisor_has_file_tools,
)
from abt.runtime.agent_node import AgentNode
from abt.runtime.tooling_resolver import AgentTooling, ToolingResolver

_FILE_PROMPT = "file-tools prompt with /workspace/context/"
_INLINE_PROMPT = "inline context body"


def _node(tmp_path: Path, **overrides: object) -> AgentNode:
    base: dict[str, object] = {
        "name": "head",
        "description": "d",
        "system_prompt": _FILE_PROMPT,
        "agent_dir": tmp_path,
        "source_path": tmp_path / "head.md",
    }
    base.update(overrides)
    return AgentNode(**base)


def _empty_tooling() -> AgentTooling:
    return AgentTooling(tools=[], skills=[], skill_allowlist=None, few_shots=[])


async def _build_head_system_prompt(
    tmp_path: Path,
    *,
    expose_fs_tools: bool | None,
    has_subagent: bool,
) -> str:
    """Exercise ``build_agent_config_from_node`` supervisor prompt gating end-to-end."""
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()

    head_kw: dict[str, object] = {"name": "head"}
    if expose_fs_tools is not None:
        head_kw["expose_fs_tools"] = expose_fs_tools
    if has_subagent:
        head_kw["activates"] = [{"name": "leaf"}]

    head = _node(tmp_path, **head_kw)
    nodes = {"head": head}
    if has_subagent:
        nodes["leaf"] = _node(tmp_path, name="leaf")

    rr = tmp_path / "run_results"
    rr.mkdir(parents=True, exist_ok=True)
    few = tmp_path / "few_shots"
    few.mkdir(parents=True, exist_ok=True)

    delegation_ctx = nullcontext()
    if has_subagent:
        fake_subagent = MagicMock(name="CompiledSubAgent")
        delegation_ctx = patch(
            "abt.runtime.agent_build.builder.build_delegation_entry",
            new=AsyncMock(return_value=(fake_subagent, None)),
        )

    with (
        patch.object(ToolingResolver, "resolve", new=AsyncMock(return_value=_empty_tooling())),
        delegation_ctx,
    ):
        cfg = await build_agent_config_from_node(
            "head",
            head,
            nodes,
            tools_registry={},
            run_results_dir=rr,
            few_shots_dir=few,
            pre_loaded_few_shots_by_name=None,
            package_root=tmp_path,
            abt_project_root=tmp_path,
            default_run_results_dir=rr,
            runtime_no_file_tools_prompt_by_name={"head": _INLINE_PROMPT},
        )
    return cfg.system_prompt


def test_supervisor_has_file_tools_leaf_never_uses_paths(tmp_path: Path) -> None:
    node = _node(tmp_path, expose_fs_tools=True)
    assert supervisor_has_file_tools(node, has_subagents=False) is False


def test_supervisor_has_file_tools_delegating_respects_expose_fs_tools(tmp_path: Path) -> None:
    node = _node(tmp_path, expose_fs_tools=False)
    assert supervisor_has_file_tools(node, has_subagents=True) is False
    node_enabled = _node(tmp_path, expose_fs_tools=True)
    assert supervisor_has_file_tools(node_enabled, has_subagents=True) is True


def test_select_system_prompt_uses_helper_gating(tmp_path: Path) -> None:
    node = _node(tmp_path, expose_fs_tools=False)
    out = select_system_prompt(
        node,
        has_file_tools=supervisor_has_file_tools(node, has_subagents=True),
        runtime_no_file_tools_prompt=_INLINE_PROMPT,
    )
    assert out == _INLINE_PROMPT


@pytest.mark.asyncio
async def test_builder_leaf_supervisor_uses_inline_prompt(tmp_path: Path) -> None:
    prompt = await _build_head_system_prompt(tmp_path, expose_fs_tools=True, has_subagent=False)
    assert prompt == _INLINE_PROMPT


@pytest.mark.asyncio
async def test_builder_delegating_supervisor_with_fs_tools_uses_file_prompt(tmp_path: Path) -> None:
    prompt = await _build_head_system_prompt(tmp_path, expose_fs_tools=True, has_subagent=True)
    assert prompt == _FILE_PROMPT


@pytest.mark.asyncio
async def test_builder_delegating_supervisor_without_fs_tools_uses_inline_prompt(tmp_path: Path) -> None:
    prompt = await _build_head_system_prompt(tmp_path, expose_fs_tools=False, has_subagent=True)
    assert prompt == _INLINE_PROMPT
