"""Unit tests for ``abt list -s`` selector resolution."""

from __future__ import annotations

import pytest

from abt.artifacts.models import SCHEMA_VERSION, ActivatesRef, AgentResource, ManifestMetadata, WritableManifest
from abt.selector import resolve_list_selector


def _ar(
    *,
    name: str,
    tags: list[str] | None = None,
    activates: list[ActivatesRef] | None = None,
) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="Test agent with a long enough description.",
        system_prompt="You are helpful.",
        source_path=f"agents/{name}.md",
        tools=[],
        activates=activates or [],
        few_shots=[],
        tags=list(tags or []),
    )


def _manifest(agents: dict[str, AgentResource]) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            schema_version=SCHEMA_VERSION,
            generated_at="2020-01-01T00:00:00+00:00",
            invocation_id="00000000-0000-0000-0000-000000000000",
            project_name="t",
        ),
        agents=agents,
        parent_map={k: [] for k in agents},
        child_map={k: [] for k in agents},
        skills=[],
        mcps=[],
        workflows={},
    )


def test_list_selector_tag() -> None:
    a = _ar(name="a", tags=["infra"])
    b = _ar(name="b", tags=["app"])
    m = _manifest({"a": a, "b": b})
    assert resolve_list_selector(m, "tag:infra") == frozenset({"a"})
    assert resolve_list_selector(m, "TAG:infra") == frozenset({"a"})


def test_list_selector_tag_empty_raises() -> None:
    m = _manifest({"a": _ar(name="a")})
    with pytest.raises(ValueError, match="non-empty tag"):
        resolve_list_selector(m, "tag:  ")


def test_list_selector_tag_no_match_raises() -> None:
    m = _manifest({"a": _ar(name="a", tags=["x"])})
    with pytest.raises(ValueError, match="No agents with tag"):
        resolve_list_selector(m, "tag:missing")


def test_list_selector_bare_name_is_isolation_only() -> None:
    """A bare name is just that agent — no upstream expansion."""
    leaf = _ar(name="leaf", activates=[ActivatesRef(name="mid")])
    mid = _ar(name="mid", activates=[ActivatesRef(name="root")])
    root = _ar(name="root")
    m = _manifest({"leaf": leaf, "mid": mid, "root": root})
    assert resolve_list_selector(m, "leaf") == frozenset({"leaf"})
    assert resolve_list_selector(m, "root") == frozenset({"root"})


def test_list_selector_unknown_agent() -> None:
    m = _manifest({"a": _ar(name="a")})
    with pytest.raises(ValueError, match="Unknown agent"):
        resolve_list_selector(m, "zzz")
