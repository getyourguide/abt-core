"""Unit tests for CLI bootstrap helpers."""

from __future__ import annotations

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest


def _minimal_manifest_one_agent() -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="uuid",
            project_name="p",
        ),
        agents={
            "a": AgentResource(
                unique_id="agent.p.a",
                name="a",
                description="d",
                source_path="agents/a.md",
                system_prompt="p",
                tags=["t1"],
            ),
            "b": AgentResource(
                unique_id="agent.p.b",
                name="b",
                description="d",
                source_path="agents/b.md",
                system_prompt="p",
            ),
        },
        parent_map={"a": [], "b": []},
        child_map={"a": [], "b": []},
        skills=[],
        mcps=[],
        contexts=[],
    )


def test_minimal_manifest_fixture_has_two_agents() -> None:
    m = _minimal_manifest_one_agent()
    assert set(m.agents) == {"a", "b"}
