"""A node's own ``subagents:`` tree is always wired in full.

Without wired subagents, ``create_agent_from_config`` does not build the ``task`` tool, so a
delegating agent silently becomes a leaf. See ``tests/integration/test_workflow_node_subagents_wiring.py``
for the compile -> dispatch -> bound-tools end-to-end proof.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.project import clear_abt_yaml_cache
from abt.runtime.agent_build.builder import build_agent_config_from_node
from abt.runtime.agent_node import AgentNode
from abt.runtime.tooling_resolver import AgentTooling, ToolingResolver


def _node(tmp_path: Path, **overrides: object) -> AgentNode:
    base: dict[str, object] = {
        "name": "head",
        "description": "d",
        "system_prompt": "prompt",
        "agent_dir": tmp_path,
        "source_path": tmp_path / "head.md",
    }
    base.update(overrides)
    return AgentNode(**base)


def _empty_tooling() -> AgentTooling:
    return AgentTooling(tools=[], skills=[], skill_allowlist=None, few_shots=[])


def _loom_node(tmp_path: Path, name: str) -> AgentNode:
    node = _node(tmp_path, name=name)
    node._loom_origin = "loom:producer"
    return node


async def _delegation_budgets(tmp_path: Path, *, local: bool, loom_depths: tuple[int | None, ...]) -> dict[str, object]:
    """Budget ``build_agent_config_from_node`` hands ``build_delegation_entry`` for each dependency."""
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()

    nodes = {"leaf": _node(tmp_path, name="leaf")}
    activates: list[dict[str, object]] = [{"name": "leaf"}] if local else []
    for i, depth in enumerate(loom_depths):
        nodes[f"loom{i}"] = _loom_node(tmp_path, f"loom{i}")
        activates.append({"name": f"loom{i}", **({} if depth is None else {"depth": depth})})
    head = _node(tmp_path, activates=activates)
    nodes["head"] = head

    rr = tmp_path / "run_results"
    rr.mkdir(parents=True, exist_ok=True)
    few = tmp_path / "few_shots"
    few.mkdir(parents=True, exist_ok=True)

    with (
        patch.object(ToolingResolver, "resolve", new=AsyncMock(return_value=_empty_tooling())),
        patch(
            "abt.runtime.agent_build.builder.build_delegation_entry",
            new=AsyncMock(return_value=(MagicMock(name="CompiledSubAgent"), None)),
        ) as delegation,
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
        )
    assert len(cfg.subagents) == delegation.await_count
    return {call.args[0]: call.args[3] for call in delegation.await_args_list}


@pytest.mark.asyncio
async def test_local_subagents_are_wired_with_an_unbounded_budget(tmp_path: Path) -> None:
    assert await _delegation_budgets(tmp_path, local=True, loom_depths=()) == {"leaf": None}


@pytest.mark.asyncio
async def test_a_loom_dependency_keeps_its_own_depth_next_to_local_subagents(tmp_path: Path) -> None:
    budgets = await _delegation_budgets(tmp_path, local=True, loom_depths=(0, 2, None))
    assert budgets == {"leaf": None, "loom0": 0, "loom1": 2, "loom2": None}
