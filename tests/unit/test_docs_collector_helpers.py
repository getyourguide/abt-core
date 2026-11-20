"""Unit tests for docs collector internals (skill resolution, workflow trigger rows)."""

from __future__ import annotations

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.artifacts.models import PromptResource
from abt.docs.collector import (
    _build_agent_workflow_memberships,
    _build_workflows_docs,
    _resolve_agent_skill_blocks,
    _skill_candidates,
    _workflow_doc,
    _workflow_node_detail,
    _workflow_trigger_row,
)
from abt.runtime.agent_spec import ResourceRef
from abt.sources import SourceResource
from abt.triggers import TriggerResource
from abt.workflows import WorkflowResource
from abt.workflows.desugar import parse_edges


def _workflow_from_edges(name: str, raw_edges: list) -> WorkflowResource:
    return WorkflowResource(
        unique_id=f"workflow.test.{name}",
        name=name,
        edges=tuple(parse_edges(raw_edges, workflow_name=name)),
        source_path="workflows/flow.yaml",
    )


def test_skill_candidates_unknown_returns_empty() -> None:
    assert _skill_candidates("/missing", {}) == []


def test_skill_candidates_matches_with_trailing_slash_key() -> None:
    skills = {"/repo/skills/": {"path": "/repo/skills/", "id": "root"}}
    assert _skill_candidates("/repo/skills", skills) == [skills["/repo/skills/"]]


def test_skill_candidates_prefix_expands_under_skills_root() -> None:
    # Exact ``/p/skills`` key would win; only deeper paths exercise prefix expansion.
    skills_by_path = {
        "/p/skills/alpha": {"path": "/p/skills/alpha", "title": "A"},
    }
    got = _skill_candidates("/p/skills", skills_by_path)
    paths = {s["path"] for s in got}
    assert paths == {"/p/skills/alpha"}


def test_resolve_agent_skill_blocks_prefixes_and_dedupes() -> None:
    skills = {"/skills/x": {"path": "/skills/x", "n": 1}}
    out = _resolve_agent_skill_blocks(["skills/x", "/skills/x"], skills)
    assert len(out) == 1
    assert out[0]["path"] == "/skills/x"


def _trigger(**overrides: object) -> TriggerResource:
    defaults: dict[str, object] = {
        "unique_id": "trigger.proj.on_flow",
        "name": "on_flow",
        "type": "webhook",
        "description": "Fires on flow event.",
        "credentials_ns": "webhook_ns",
        "config": {"path": "/hook"},
        "filter": {},
        "enabled": True,
        "source_path": "triggers/on_flow.yaml",
        "tags": ["flow"],
    }
    defaults.update(overrides)
    return TriggerResource(**defaults)


def test_workflow_trigger_row_none_returns_none() -> None:
    assert _workflow_trigger_row(None, {}) is None


def test_workflow_trigger_row_bound_ref_includes_vars() -> None:
    triggers = {"on_flow": _trigger()}
    ref = ResourceRef(ref="on_flow", vars={"ticket_id": "{{ event.ticket_id }}"})

    row = _workflow_trigger_row(ref, triggers)

    assert row is not None
    assert row["ref"] == "on_flow"
    assert row["vars"] == {"ticket_id": "{{ event.ticket_id }}"}
    assert row["found"] is True
    assert row["type"] == "webhook"
    assert row["enabled"] is True
    assert row["tags"] == ["flow"]
    assert row["config_keys"] == ["path"]


def test_workflow_trigger_row_bare_ref_has_no_vars() -> None:
    triggers = {"on_flow": _trigger()}
    ref = ResourceRef(ref="on_flow")

    row = _workflow_trigger_row(ref, triggers)

    assert row is not None
    assert row["ref"] == "on_flow"
    assert row["vars"] == {}
    assert row["found"] is True


def test_workflow_trigger_row_unresolved_ref() -> None:
    ref = ResourceRef(ref="missing", vars={"a": "b"})

    row = _workflow_trigger_row(ref, {})

    assert row == {"ref": "missing", "vars": {"a": "b"}, "found": False}


# ---------------------------------------------------------------------------
# Lineage tab: node-kind-aware workflow docs
# ---------------------------------------------------------------------------


def _digest_manifest() -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents={
            "my_agent": AgentResource(
                unique_id="agent.test-project.my_agent",
                name="my_agent",
                description="d",
                source_path="agents/my_agent.md",
                system_prompt="p",
            ),
        },
        sources={
            "my_source": SourceResource(
                unique_id="source.test-project.my_source",
                name="my_source",
                type="http",
                credentials_ns="my_source",
                source_path="sources/my_source.yaml",
            ),
        },
        workflows={
            "digest": _workflow_from_edges(
                "digest", [["START", "my_source"], ["my_source", "my_agent"], ["my_agent", "END"]]
            ),
        },
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        contexts=[],
    )


def test_workflow_doc_agents_list_excludes_source_nodes() -> None:
    workflow = _workflow_from_edges("digest", [["START", "my_source"], ["my_source", "my_agent"], ["my_agent", "END"]])
    doc = _workflow_doc(
        workflow,
        triggers={},
        node_kinds={"my_source": "source", "my_agent": "agent"},
        manifest=_digest_manifest(),
    )

    assert doc["agents"] == ["my_agent"]
    assert {"name": "my_agent", "kind": "agent"} in doc["nodes"]
    source_node = next(n for n in doc["nodes"] if n["name"] == "my_source")
    assert source_node["kind"] == "source"
    assert source_node["type"] == "http"
    assert source_node["credentials"] == "my_source"


def test_build_workflows_docs_filters_source_nodes_via_manifest() -> None:
    manifest = _digest_manifest()

    docs = _build_workflows_docs(manifest)

    assert len(docs) == 1
    assert docs[0]["agents"] == ["my_agent"]
    source_node = next(n for n in docs[0]["nodes"] if n["name"] == "my_source")
    assert source_node["kind"] == "source"
    assert source_node["type"] == "http"


def test_workflow_node_detail_flags_a_templated_prompt() -> None:
    manifest = _digest_manifest()
    manifest = manifest.model_copy(
        update={
            "prompts": {
                "digest_task": PromptResource(
                    unique_id="prompt.test-project.digest_task",
                    name="digest_task",
                    source_path="prompts/digest_task.md",
                    content="Summarize:\n\n{{ upstream('standup_notes') }}",
                    compiled_content="Summarize:\n\n{{ upstream('standup_notes') }}",
                )
            }
        }
    )
    detail = _workflow_node_detail("digest_task", "prompt", manifest=manifest)
    assert detail["is_templated"] is True
    assert "upstream" in detail["content_preview"]


def test_workflow_node_detail_flags_a_static_prompt() -> None:
    manifest = _digest_manifest()
    manifest = manifest.model_copy(
        update={
            "prompts": {
                "static_task": PromptResource(
                    unique_id="prompt.test-project.static_task",
                    name="static_task",
                    source_path="prompts/static_task.md",
                    content="Just do the thing, no placeholders here.",
                    compiled_content="Just do the thing, no placeholders here.",
                )
            }
        }
    )
    detail = _workflow_node_detail("static_task", "prompt", manifest=manifest)
    assert detail["is_templated"] is False


def test_build_agent_workflow_memberships_ignores_source_nodes() -> None:
    manifest = _digest_manifest()

    memberships = _build_agent_workflow_memberships(manifest)

    assert "my_source" not in memberships
    assert "my_agent" in memberships
