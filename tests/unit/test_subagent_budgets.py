"""Tests for delegated subagent model-call and token budget resolution via middleware."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.exceptions import BudgetConfigError
from abt.project import ProjectConfig, clear_abt_yaml_cache
from abt.runtime.agent_build.agent_config import resolve_agent_config
from abt.runtime.agent_build.budget_resolver import resolve_agent_budgets, validate_subagent_budgets
from abt.runtime.agent_node import AgentNode


def _minimal_node(**kwargs: object) -> AgentNode:
    base = {
        "name": "leaf",
        "description": "d",
        "system_prompt": "sys",
        "agent_dir": Path("/tmp"),
        "source_path": Path("/tmp/a.md"),
    }
    base.update(kwargs)
    return AgentNode.model_validate(base)


def _mw_mmc(n: int) -> list[dict]:
    return [{"model_call_limit": {"max_model_calls": n}}]


def _mw_mtt(n: int) -> list[dict]:
    return [{"token_budget": {"max_total_tokens": n}}]


def test_resolve_agent_budgets_supervisor_reads_own_middleware() -> None:
    mmc, mtt = resolve_agent_budgets(role="supervisor", middleware_declarations=_mw_mmc(200))
    assert mmc == 200
    assert mtt is None


def test_resolve_agent_budgets_subagent_reads_own_middleware() -> None:
    mmc, _ = resolve_agent_budgets(role="leaf_subagent", middleware_declarations=_mw_mmc(25))
    assert mmc == 25


def test_resolve_agent_budgets_subagent_explicit_override_wins() -> None:
    mmc, _ = resolve_agent_budgets(
        role="leaf_subagent",
        middleware_declarations=_mw_mmc(25),
        delegation_overrides={"max_model_calls": 20},
    )
    assert mmc == 20


def test_resolve_agent_budgets_subagent_unbounded_when_no_middleware() -> None:
    mmc, _ = resolve_agent_budgets(role="leaf_subagent", middleware_declarations=[])
    assert mmc is None


def test_validate_subagent_budgets_allows_when_no_parent_cap() -> None:
    validate_subagent_budgets(
        parent_name="parent",
        parent_max_total_tokens=None,
        subagent_name="leaf",
        subagent_middleware_declarations=_mw_mtt(999999),
    )


def test_validate_subagent_budgets_rejects_subagent_over_parent() -> None:
    with pytest.raises(BudgetConfigError, match="max_total_tokens=400000"):
        validate_subagent_budgets(
            parent_name="mock-brain",
            parent_max_total_tokens=300000,
            subagent_name="leaf",
            subagent_middleware_declarations=[],
            delegation_overrides={"max_total_tokens": 400000},
        )


def test_validate_subagent_budgets_skips_when_parent_unbounded() -> None:
    validate_subagent_budgets(
        parent_name="parent",
        parent_max_total_tokens=None,
        subagent_name="leaf",
        subagent_middleware_declarations=_mw_mtt(999),
    )


def test_resolve_agent_config_supervisor_reads_middleware(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  middleware:\n    - model_call_limit:\n        max_model_calls: 200\n",
        encoding="utf-8",
    )
    clear_abt_yaml_cache()
    node = _minimal_node()
    pc = ProjectConfig.from_abt_yaml(tmp_path)
    cfg = resolve_agent_config(
        node,
        role="supervisor",
        name="head",
        system_prompt="p",
        tools=[],
        few_shots=[],
        skills=[],
        skill_allowlist=None,
        recursion_limit=150,
        project_root=tmp_path,
        project_config=pc,
        project_confirmation=None,
        project_tools=None,
        project_general_purpose=None,
    )
    mmc = [e for e in cfg.middleware_declarations if "model_call_limit" in e]
    assert mmc and (mmc[0]["model_call_limit"].get("max_model_calls") == 200)


def test_resolve_agent_config_leaf_uses_own_middleware(tmp_path: Path) -> None:
    """Subagent with its own model_call_limit middleware gets that cap (no subagent_default magic)."""
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    clear_abt_yaml_cache()
    node = _minimal_node(middleware=[{"model_call_limit": {"max_model_calls": 12}}])
    pc = ProjectConfig.from_abt_yaml(tmp_path)
    cfg = resolve_agent_config(
        node,
        role="leaf_subagent",
        system_prompt="p",
        tools=[],
        few_shots=[],
        skills=[],
        skill_allowlist=None,
        recursion_limit=40,
        project_root=tmp_path,
        project_config=pc,
        project_confirmation=None,
        project_tools=None,
        project_general_purpose=None,
    )
    mmc = [e for e in cfg.middleware_declarations if "model_call_limit" in e]
    assert mmc
    cap = mmc[0]["model_call_limit"].get("max_model_calls")
    assert cap == 12
