"""build_subagent_from_node wraps CompiledSubAgent in BackgroundSubagent when mode=async."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.runtime.agent_build.background_subagent import BackgroundSubagent
from abt.runtime.agent_build.delegation_graph import build_delegation_entry, build_subagent_from_node
from abt.runtime.agent_node import AgentNode
from abt.runtime.tooling_resolver import AgentTooling, ToolingResolver


def _node(tmp_path: Path, **overrides: object) -> AgentNode:
    base: dict[str, object] = {
        "name": "leaf",
        "description": "d",
        "system_prompt": "leaf prompt",
        "agent_dir": tmp_path,
        "source_path": tmp_path / "leaf.md",
    }
    base.update(overrides)
    return AgentNode(**base)


def _empty_tooling() -> AgentTooling:
    return AgentTooling(tools=[], skills=[], skill_allowlist=None, few_shots=[])


@pytest.mark.asyncio
async def test_build_subagent_from_node_wraps_async_mode(monkeypatch, tmp_path):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    leaf_node = _node(tmp_path)
    resolver = MagicMock(spec=ToolingResolver)
    resolver.resolve = AsyncMock(return_value=_empty_tooling())

    fake_runnable = MagicMock(name="runnable")
    fake_runnable.with_config = None

    with patch("abt.runtime.create_agent_from_config", return_value=fake_runnable):
        compiled = await build_subagent_from_node(
            node=leaf_node,
            resolver=resolver,
            run_results_dir=tmp_path,
            project_root=tmp_path,
            delegation_overrides={"mode": "async"},
        )
    assert isinstance(compiled, BackgroundSubagent)
    assert compiled.compiled["name"] == "leaf"


@pytest.mark.asyncio
async def test_build_subagent_from_node_defaults_to_sync(monkeypatch, tmp_path):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    leaf_node = _node(tmp_path)
    resolver = MagicMock(spec=ToolingResolver)
    resolver.resolve = AsyncMock(return_value=_empty_tooling())

    fake_runnable = MagicMock(name="runnable")
    fake_runnable.with_config = None

    with patch("abt.runtime.create_agent_from_config", return_value=fake_runnable):
        compiled = await build_subagent_from_node(
            node=leaf_node,
            resolver=resolver,
            run_results_dir=tmp_path,
            project_root=tmp_path,
            delegation_overrides=None,
        )
    assert not isinstance(compiled, BackgroundSubagent)


async def test_build_subagent_from_node_explicit_sync_opts_out(monkeypatch, tmp_path):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    leaf_node = _node(tmp_path)
    resolver = MagicMock(spec=ToolingResolver)
    resolver.resolve = AsyncMock(return_value=_empty_tooling())

    fake_runnable = MagicMock(name="runnable")
    fake_runnable.with_config = None

    with patch("abt.runtime.create_agent_from_config", return_value=fake_runnable):
        compiled = await build_subagent_from_node(
            node=leaf_node,
            resolver=resolver,
            run_results_dir=tmp_path,
            project_root=tmp_path,
            delegation_overrides={"mode": "sync"},
        )
    assert not isinstance(compiled, BackgroundSubagent)


async def _build_entry(tmp_path: Path, dep_node: AgentNode, dep_overrides: dict, nodes: dict) -> object:
    fake_runnable = MagicMock(name="runnable")
    fake_runnable.with_config = None
    resolver = MagicMock(spec=ToolingResolver)
    resolver.resolve = AsyncMock(return_value=_empty_tooling())
    with patch("abt.runtime.create_agent_from_config", return_value=fake_runnable):
        entry = await build_delegation_entry(
            dep_node.name,
            dep_node,
            dep_overrides,
            None,
            nodes=nodes,
            nesting_level=1,
            resolver=resolver,
            run_results_dir=tmp_path,
            pre_loaded_few_shots_by_name=None,
            package_root=tmp_path,
            abt_project_root=tmp_path,
            default_run_results_dir=tmp_path,
        )
    return entry


@pytest.mark.asyncio
async def test_build_delegation_entry_wraps_nested_supervisor_when_mode_async(monkeypatch, tmp_path):
    """The recursive (nested-supervisor) return point wraps too, not just the leaf one."""
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    grandchild = _node(tmp_path, name="grandchild")
    mid = _node(tmp_path, name="mid", subagents=["grandchild"])

    entry = await _build_entry(tmp_path, mid, {"mode": "async"}, {"grandchild": grandchild})

    assert isinstance(entry, BackgroundSubagent)
    assert entry.compiled["name"] == "mid"


@pytest.mark.asyncio
async def test_build_delegation_entry_nested_supervisor_defaults_to_sync(monkeypatch, tmp_path):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    grandchild = _node(tmp_path, name="grandchild")
    mid = _node(tmp_path, name="mid", subagents=["grandchild"])

    entry = await _build_entry(tmp_path, mid, {}, {"grandchild": grandchild})

    assert not isinstance(entry, BackgroundSubagent)


async def test_build_delegation_entry_nested_supervisor_explicit_sync_opts_out(monkeypatch, tmp_path):
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    grandchild = _node(tmp_path, name="grandchild")
    mid = _node(tmp_path, name="mid", subagents=["grandchild"])

    entry = await _build_entry(tmp_path, mid, {"mode": "sync"}, {"grandchild": grandchild})

    assert not isinstance(entry, BackgroundSubagent)


@pytest.mark.parametrize("mode", ["async", "fork"])
@pytest.mark.asyncio
async def test_build_delegation_entry_warns_when_remote_loom_dep_requests_unsupported_mode(
    monkeypatch, tmp_path, caplog, mode
):
    """Background dispatch and fork are out of scope for remote (loom) deps — but it must not be silent."""
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    remote_node = _node(tmp_path, name="remote-dep")
    remote_node.loom_remote = SimpleNamespace(endpoint="https://example.invalid/agent")

    with (
        caplog.at_level(logging.WARNING),
        patch("abt.loom.remote_tool.build_remote_subagent_runnable", return_value=MagicMock()),
    ):
        entry = await _build_entry(tmp_path, remote_node, {"mode": mode}, {})

    assert not isinstance(entry, BackgroundSubagent)
    assert "mode" not in entry
    assert any(f"resolves to mode: {mode}, which is not supported" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("mode", "expected"), [("fork", "fork"), ("sync", None)])
@pytest.mark.asyncio
async def test_build_subagent_from_node_fork_sets_deepagents_mode(monkeypatch, tmp_path, mode, expected):
    """``fork`` reaches deepagents as ``CompiledSubAgent["mode"]``; ``sync`` leaves the spec untouched."""
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    resolver = MagicMock(spec=ToolingResolver)
    resolver.resolve = AsyncMock(return_value=_empty_tooling())
    fake_runnable = MagicMock(name="runnable")
    fake_runnable.with_config = None

    with patch("abt.runtime.create_agent_from_config", return_value=fake_runnable):
        compiled = await build_subagent_from_node(
            node=_node(tmp_path),
            resolver=resolver,
            run_results_dir=tmp_path,
            project_root=tmp_path,
            delegation_overrides={"mode": mode},
        )

    assert not isinstance(compiled, BackgroundSubagent)
    assert compiled.get("mode") == expected
    assert compiled["name"] == "leaf"
    assert compiled["runnable"] is fake_runnable


@pytest.mark.parametrize("mode", ["async", "fork"])
@pytest.mark.asyncio
async def test_remote_loom_dep_warns_for_mode_inherited_from_env(monkeypatch, tmp_path, caplog, mode):
    """The warning follows the *effective* mode, not only a per-reference ``mode:``."""
    monkeypatch.setenv("ABT_SUBAGENTS_MODE", mode)
    from abt.infra.config.settings import reset_settings

    reset_settings()
    remote_node = _node(tmp_path, name="remote-dep")
    remote_node.loom_remote = SimpleNamespace(endpoint="https://example.invalid/agent")

    with (
        caplog.at_level(logging.WARNING),
        patch("abt.loom.remote_tool.build_remote_subagent_runnable", return_value=MagicMock()),
    ):
        entry = await _build_entry(tmp_path, remote_node, {}, {})

    reset_settings()
    assert "mode" not in entry
    assert any(f"resolves to mode: {mode}, which is not supported" in r.getMessage() for r in caplog.records)
