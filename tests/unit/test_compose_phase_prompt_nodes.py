"""Tests for build_prompt_node_renderer — the real prompt-node executor wired into dispatch."""

from __future__ import annotations

from abt.artifacts.models import ManifestMetadata, PromptResource, WritableManifest
from abt.commands.dispatch_run.compose_phase import build_prompt_node_renderer


def _fake_manifest_with_prompts(prompts: dict[str, str]) -> WritableManifest:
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
        prompts={
            name: PromptResource(
                unique_id=f"prompt.p.{name}",
                name=name,
                source_path=f"prompts/{name}.md",
                content=content,
                compiled_content=content,
            )
            for name, content in prompts.items()
        },
    )


async def test_prompt_node_renderer_expands_upstream_refs_against_compiled_content() -> None:
    manifest = _fake_manifest_with_prompts({"digest_task": "Summarize:\n{{ upstream('standup_notes') }}"})
    renderer = build_prompt_node_renderer(manifest=manifest)
    result = await renderer("digest_task", {"standup_notes": "Alice shipped X."})
    assert result.ok
    assert result.text == "Summarize:\nAlice shipped X."


async def test_prompt_node_renderer_fails_closed_on_an_unknown_prompt_name() -> None:
    renderer = build_prompt_node_renderer(manifest=_fake_manifest_with_prompts({}))
    result = await renderer("nonexistent", {})
    assert not result.ok
