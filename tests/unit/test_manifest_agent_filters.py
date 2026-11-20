"""Unit tests for :mod:`abt.manifest_agent_filters`."""

from __future__ import annotations

import pytest

from abt.artifacts.models import SCHEMA_VERSION, ActivatesRef, AgentResource, ManifestMetadata, WritableManifest
from abt.manifest_agent_filters import agents_matching_tag


def _agent(name: str, *, tags: list[str] | None = None, activates: list[str] | None = None) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="Long enough description for validation.",
        system_prompt="You are helpful.",
        runtime_system_prompt="You are helpful.",
        source_path=f"agents/{name}.md",
        tags=list(tags or []),
        activates=[ActivatesRef(name=n) for n in (activates or [])],
    )


def _manifest(*, agents: dict[str, AgentResource]) -> WritableManifest:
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
    )


def test_agents_matching_tag() -> None:
    m = _manifest(agents={"a": _agent("a", tags=["x"]), "b": _agent("b")})
    assert agents_matching_tag(m, "x") == frozenset({"a"})
    with pytest.raises(ValueError, match="No agents found with tag"):
        agents_matching_tag(m, "missing")
