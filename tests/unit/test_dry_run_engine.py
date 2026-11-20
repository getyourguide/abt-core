"""Unit tests for dry-run topology, serialization, and empty edge cases."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import ActivatesRef, AgentResource, ManifestMetadata, WritableManifest
from abt.cli._render.dry_run_render import render_dry_run_plan
from abt.commands import dry_run as dr
from abt.commands.dry_run import (
    DryRunPlan,
    build_run_agent_section,
    build_test_section,
)
from abt.selector import SelectedAgent


@pytest.fixture
def hello_world_root() -> Path:
    return Path(__file__).resolve().parents[2] / "examples" / "hello-world"


def _meta() -> ManifestMetadata:
    return ManifestMetadata(
        abt_version="0.0.0",
        schema_version="v1",
        generated_at="2026-01-01T00:00:00+00:00",
        invocation_id="u",
        project_name="p",
    )


def _agent(name: str, *, parents: list[str]) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.p.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="You are test.",
        activates=[ActivatesRef(name=p) for p in parents],
    )


def _manifest(agents: dict[str, AgentResource]) -> WritableManifest:
    return WritableManifest(
        metadata=_meta(),
        agents=agents,
        parent_map={n: [] for n in agents},
        child_map={n: [] for n in agents},
        skills=[],
        mcps=[],
    )


def test_topo_order_linear_chain() -> None:
    m = _manifest(
        {
            "head": _agent("head", parents=["mid"]),
            "mid": _agent("mid", parents=["leaf"]),
            "leaf": _agent("leaf", parents=[]),
        }
    )
    closure = frozenset({"head", "mid", "leaf"})
    assert dr._topo_execution_order(closure, m) == ["leaf", "mid", "head"]


def test_topo_order_cycle_falls_back_to_sorted() -> None:
    m = _manifest(
        {
            "a": _agent("a", parents=["b"]),
            "b": _agent("b", parents=["a"]),
        }
    )
    closure = frozenset({"a", "b"})
    assert dr._topo_execution_order(closure, m) == ["a", "b"]


def test_build_run_agent_section_unbounded_includes_upstream() -> None:
    m = _manifest(
        {
            "head": _agent("head", parents=["leaf"]),
            "leaf": _agent("leaf", parents=[]),
        }
    )
    sel = SelectedAgent(name="head")
    sec = build_run_agent_section(
        m,
        sel,
        resolved_prompt="ping",
        prompt_stem_or_raw="ping",
        project_root=Path("/tmp"),
    )
    assert sec.execution_order == ("leaf", "head")


def test_render_test_section_no_suites_warning(capsys: pytest.CaptureFixture[str]) -> None:
    plan = DryRunPlan(
        "test",
        "/r",
        "n",
        "v1",
        "m",
        dr.TestDryRunSection(suites=()),
    )
    render_dry_run_plan(plan, use_c=False)
    out = capsys.readouterr().out
    assert "No matching test suites" in out


def test_build_test_section_filter_miss_returns_empty(hello_world_root: Path) -> None:
    sec = build_test_section(project_root=hello_world_root, agent_names=["__no_tests_for_this_agent__"])
    assert sec.suites == ()
