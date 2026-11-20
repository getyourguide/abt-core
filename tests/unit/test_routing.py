"""Tests for :mod:`abt.commands.routing`."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.artifacts import ActivatesRef, AgentResource, ManifestMetadata, WritableManifest
from abt.commands.routing import (
    RoutingDecision,
    RoutingLLMOutput,
    RoutingStrategy,
    build_routing_catalog,
    maybe_route_without_llm,
    normalize_routing_decision,
    route_query,
    routing_decision_to_execution_plan,
    routing_preview_target_and_kind,
)


def _ar(
    name: str,
    *,
    description: str = "desc",
    activates: list[ActivatesRef] | None = None,
    tags: list[str] | None = None,
) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description=description,
        source_path=f"agents/{name}.md",
        system_prompt="sys",
        activates=activates or [],
        tags=tags or [],
    )


def _manifest(
    *,
    agents: dict[str, AgentResource] | None = None,
) -> WritableManifest:
    ag = agents or {"a1": _ar("a1")}
    pm = {n: [] for n in ag}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents=ag,
        parent_map=pm,
        child_map=pm,
        skills=[],
        mcps=[],
    )


def test_normalize_agent_strategies() -> None:
    m = _manifest(agents={"a1": _ar("a1")})
    d2 = normalize_routing_decision(
        {"strategy": "delegated", "name": "a1", "reason": "deps"},
        m,
    )
    assert d2 == RoutingDecision(RoutingStrategy.AGENT_DELEGATED, "a1", "deps")
    d3 = normalize_routing_decision(
        {"strategy": "isolated", "name": "a1", "reason": "leaf"},
        m,
    )
    assert d3 == RoutingDecision(RoutingStrategy.AGENT_ISOLATED, "a1", "leaf")


def test_normalize_unknown_name() -> None:
    m = _manifest(agents={"a1": _ar("a1")})
    assert (
        normalize_routing_decision(
            {"strategy": "agent_isolated", "name": "nope", "reason": "x"},
            m,
        )
        is None
    )


def test_routing_preview_target_and_kind() -> None:
    assert routing_preview_target_and_kind(RoutingDecision(RoutingStrategy.AGENT_DELEGATED, "source-gh", "r")) == (
        "source-gh",
        "Agent",
    )
    assert routing_preview_target_and_kind(RoutingDecision(RoutingStrategy.AGENT_ISOLATED, "model-leaf", "r")) == (
        "model-leaf",
        "Agent",
    )


def test_routing_decision_to_execution_plan() -> None:
    # Execution always runs the full closure;
    # the strategy changes only the preview label.
    iso = RoutingDecision(RoutingStrategy.AGENT_ISOLATED, "a1", "r")
    p2 = routing_decision_to_execution_plan(iso)
    assert p2.selected is not None
    assert p2.selected.name == "a1"

    del_d = RoutingDecision(RoutingStrategy.AGENT_DELEGATED, "a1", "r")
    p3 = routing_decision_to_execution_plan(del_d)
    assert p3.selected is not None
    assert p3.selected.name == "a1"


def test_build_routing_catalog_agents_hints() -> None:
    m = _manifest(
        agents={
            "leaf": _ar("leaf", tags=["t1"], activates=[]),
            "root": _ar(
                "root",
                activates=[ActivatesRef(name="leaf")],
            ),
        },
    )
    cat = build_routing_catalog(m)
    assert "has_deps: false" in cat
    assert "has_deps: true" in cat
    assert "tags: t1" in cat


def test_build_routing_catalog_has_agents_section() -> None:
    m = _manifest(agents={"a1": _ar("a1")})
    cat = build_routing_catalog(m)
    assert "## Agents" in cat


def test_maybe_route_without_llm_run_single_agent() -> None:
    m = _manifest(agents={"only": _ar("only")})
    d = maybe_route_without_llm(m)
    assert d is not None
    assert d.strategy is RoutingStrategy.AGENT_ISOLATED
    assert d.name == "only"


def test_maybe_route_without_llm_run_single_agent_with_dep() -> None:
    m = _manifest(
        agents={"x": _ar("x", activates=[ActivatesRef(name="y")])},
    )
    d = maybe_route_without_llm(m)
    assert d is not None
    assert d.strategy is RoutingStrategy.AGENT_DELEGATED


def test_maybe_route_without_llm_none_when_multiple_agents() -> None:
    m = _manifest(
        agents={"a1": _ar("a1"), "a2": _ar("a2")},
    )
    assert maybe_route_without_llm(m) is None


@pytest.mark.asyncio
async def test_route_query_shortcut_no_model() -> None:
    m = _manifest(agents={"only": _ar("only")})
    with patch("abt.commands.routing.create_model") as cm:
        d = await route_query("task", m)
    cm.assert_not_called()
    assert d.name == "only"


@pytest.mark.asyncio
async def test_route_query_invokes_model_when_needed() -> None:
    m = _manifest(
        agents={"a": _ar("a"), "b": _ar("b")},
    )
    structured = MagicMock()
    structured.ainvoke = AsyncMock(
        return_value=RoutingLLMOutput(strategy="agent_isolated", name="b", reason="pick b"),
    )
    model = MagicMock()
    model.with_structured_output = MagicMock(return_value=structured)
    prof = MagicMock()
    with patch("abt.commands.routing.get_profile", return_value=prof):
        with patch("abt.commands.routing.create_model", return_value=model):
            d = await route_query("which", m)
    assert d.name == "b"
    assert d.strategy is RoutingStrategy.AGENT_ISOLATED
    structured.ainvoke.assert_awaited_once()
    model.with_structured_output.assert_called_once()


@pytest.mark.asyncio
async def test_route_query_empty_task_raises() -> None:
    m = _manifest()
    with pytest.raises(ValueError, match="non-empty"):
        await route_query("  ", m)


@pytest.mark.asyncio
async def test_route_query_nothing_in_manifest_raises() -> None:
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )
    with pytest.raises(ValueError, match="Nothing to route"):
        await route_query("x", m)
