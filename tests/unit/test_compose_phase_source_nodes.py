"""Tests for build_source_node_fetcher — the real source-node executor wired into dispatch."""

from __future__ import annotations

from abt.artifacts.models import ManifestMetadata, WritableManifest
from abt.commands.dispatch_run.compose_phase import build_source_node_fetcher
from abt.sources import SourceResource


def _source(name: str) -> SourceResource:
    return SourceResource(
        unique_id=f"source.test.{name}",
        name=name,
        type="local",
        credentials_ns="",
        config={"path": "/tmp/does-not-matter.txt"},
        source_path="sources.yaml",
    )


def _fake_manifest_with_sources(sources: dict[str, SourceResource]) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="uuid",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        sources=sources,
    )


async def test_skip_sources_returns_ok_with_empty_text() -> None:
    fetcher = build_source_node_fetcher(
        manifest=_fake_manifest_with_sources({"standup_notes": _source("standup_notes")}),
        profile=None,
        var_callable=lambda name, default="": default,
        providers_dir=None,
        skip_sources=True,
        mock_sources=None,
    )
    result = await fetcher("standup_notes")
    assert result.ok
    assert result.text == ""
    assert result.agent_name == "standup_notes"


async def test_mock_sources_short_circuits_the_real_fetch() -> None:
    fetcher = build_source_node_fetcher(
        manifest=_fake_manifest_with_sources({"standup_notes": _source("standup_notes")}),
        profile=None,
        var_callable=lambda name, default="": default,
        providers_dir=None,
        skip_sources=False,
        mock_sources={"standup_notes": "mocked payload"},
    )
    result = await fetcher("standup_notes")
    assert result.ok
    assert result.text == "mocked payload"


async def test_unknown_source_name_returns_a_failed_result_not_a_raise() -> None:
    fetcher = build_source_node_fetcher(
        manifest=_fake_manifest_with_sources({}),
        profile=None,
        var_callable=lambda name, default="": default,
        providers_dir=None,
        skip_sources=False,
        mock_sources=None,
    )
    result = await fetcher("nonexistent")
    assert not result.ok
