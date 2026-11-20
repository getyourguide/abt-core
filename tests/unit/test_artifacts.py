"""Unit tests for the artifact compilation system (abt.artifacts)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from abt.artifacts import (
    ActivatesRef,
    AgentResource,
    AgentTestSuiteManifest,
    JudgeAssertionRecord,
    ManifestMetadata,
    McpResource,
    McpToolInfo,
    SuiteCaseRecord,
    WritableManifest,
    compile_manifest,
    effective_lazy_context,
    enrich_manifest_for_docs,
    load_manifest,
    resource_to_node,
    write_manifest,
)
from abt.artifacts.compile_workflow.phase_agents import _node_to_resource
from abt.artifacts.compile_workflow.phase_discovery import _build_dag_maps
from abt.artifacts.compile_workflow.phase_finalize import _collect_skills
from abt.context import VarCallable
from abt.docs.collector import _make_agent_doc, build_data_from_manifest
from abt.exceptions import ManifestError, ProjectConfigError
from abt.runtime.agent_node import AgentNode

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_agent(
    root: Path,
    filename: str,
    *,
    description: str = "desc",
    body: str | None = None,
    tools=None,
    mode: str | None = None,
    tags: list[str] | None = None,
    needs: list[str] | None = None,
) -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm: dict = {"description": description}
    if tools:
        fm["tools"] = tools
    if mode:
        fm["mode"] = mode
    if tags is not None:
        fm["tags"] = tags
    if needs is not None:
        fm["subagents"] = needs
    stem = Path(filename).stem
    body_text = body if body is not None else f"You are {stem}"
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body_text
    (agents_dir / filename).write_text(text)


def _minimal_manifest(agents: dict[str, AgentResource] | None = None) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents=agents or {},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        contexts=[],
    )


# ---------------------------------------------------------------------------
# ManifestMetadata
# ---------------------------------------------------------------------------


def test_metadata_schema_version_default() -> None:
    meta = ManifestMetadata(
        abt_version="1.0.0",
        generated_at="2026-01-01T00:00:00+00:00",
        invocation_id="abc",
        project_name="proj",
    )
    assert meta.schema_version == "v2"


# ---------------------------------------------------------------------------
# _build_dag_maps
# ---------------------------------------------------------------------------


def _make_node(name: str, activates: list[str] | None = None) -> AgentNode:
    raw_deps = activates or []
    sp = f"You are {name}"
    return AgentNode(
        name=name,
        description="d",
        system_prompt=sp,
        raw_system_prompt=sp,
        agent_dir=Path("/tmp"),
        source_path=Path(f"/tmp/agents/{name}.md"),
        activates=raw_deps,
    )


def test_build_dag_maps_no_deps() -> None:
    nodes = {"a": _make_node("a"), "b": _make_node("b")}
    parent_map, child_map = _build_dag_maps(nodes)
    assert parent_map == {"a": [], "b": []}
    assert child_map == {"a": [], "b": []}


def test_build_dag_maps_single_dependency() -> None:
    nodes = {"supervisor": _make_node("supervisor", ["specialist"]), "specialist": _make_node("specialist")}
    parent_map, child_map = _build_dag_maps(nodes)
    assert parent_map["supervisor"] == ["specialist"]
    assert child_map["specialist"] == ["supervisor"]
    assert parent_map["specialist"] == []
    assert child_map["supervisor"] == []


def test_build_dag_maps_multiple_children() -> None:
    nodes = {
        "root": _make_node("root", ["a", "b"]),
        "a": _make_node("a"),
        "b": _make_node("b"),
    }
    parent_map, child_map = _build_dag_maps(nodes)
    assert sorted(parent_map["root"]) == ["a", "b"]
    assert child_map["a"] == ["root"]
    assert child_map["b"] == ["root"]


# ---------------------------------------------------------------------------
# _node_to_resource
# ---------------------------------------------------------------------------


def test_node_to_resource_basic(tmp_path: Path) -> None:
    node = AgentNode(
        name="my-agent",
        description="does things",
        system_prompt="You are an expert.",
        agent_dir=tmp_path,
        source_path=tmp_path / "agents" / "my-agent.md",
        model_id="claude-3",
        temperature=0.5,
        tools=["mcp__tool"],
        skills=["/.agents/skills/foo/"],
    )
    resource = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few_shots",
        context_cache={},
        var_callable=VarCallable({}),
    )
    assert resource.name == "my-agent"
    assert resource.unique_id == "agent.proj.my-agent"
    assert resource.model_id == "claude-3"
    assert resource.temperature == 0.5
    assert resource.tools == ["mcp__tool"]
    assert resource.skills == ["/.agents/skills/foo/"]
    assert resource.system_prompt == "You are an expert."
    assert resource.source_path == "agents/my-agent.md"
    assert resource.activates == []
    assert resource.few_shots == []
    assert resource.tags == []


def test_node_to_resource_includes_tags(tmp_path: Path) -> None:
    node = AgentNode(
        name="tagged",
        description="d",
        system_prompt="You are tagged.",
        agent_dir=tmp_path,
        source_path=tmp_path / "agents" / "tagged.md",
        tags=["incident", "platform"],
    )
    resource = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few_shots",
        context_cache={},
        var_callable=VarCallable({}),
    )
    assert resource.tags == ["incident", "platform"]


def test_node_to_resource_python_source_omits_prompt(tmp_path: Path) -> None:
    node = AgentNode(
        name="py-agent",
        description="does things",
        system_prompt="Dynamic prompt that should not be compiled",
        agent_dir=tmp_path,
        source_path=tmp_path / "agents" / "py_agent.py",
    )
    resource = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few_shots",
        context_cache={},
        var_callable=VarCallable({}),
    )
    assert resource.system_prompt == ""


def test_node_to_resource_activates_with_overrides(tmp_path: Path) -> None:
    node = AgentNode(
        name="supervisor",
        description="orchestrates",
        system_prompt="You are a supervisor.",
        agent_dir=tmp_path,
        source_path=tmp_path / "agents" / "supervisor.md",
        activates=[{"specialist": {"model_id": "fast-model", "temperature": 0.1}}],
    )
    resource = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few_shots",
        context_cache={},
        var_callable=VarCallable({}),
    )
    assert len(resource.activates) == 1
    dep = resource.activates[0]
    assert dep.name == "specialist"
    assert dep.model_id_override == "fast-model"
    assert dep.temperature_override == 0.1


def test_node_to_resource_activates_mode_override_roundtrip(tmp_path: Path) -> None:
    """Regression test: ``mode`` (async/sync dispatch override) must survive the
    full compile round trip: AgentNode -> AgentResource (manifest) -> AgentNode.

    The compiled manifest must keep this override (``ActivatesRef.mode_override``), or background-subagent
    dispatch mode is lost at compile time.
    """
    (tmp_path / "agents").mkdir()
    node = AgentNode(
        name="supervisor",
        description="orchestrates",
        system_prompt="You are a supervisor.",
        agent_dir=tmp_path,
        source_path=tmp_path / "agents" / "supervisor.md",
        activates=[{"name": "specialist", "mode": "async"}],
    )
    resource = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few_shots",
        context_cache={},
        var_callable=VarCallable({}),
    )
    assert len(resource.activates) == 1
    dep = resource.activates[0]
    assert dep.name == "specialist"
    assert dep.mode_override == "async"

    (tmp_path / "agents" / "supervisor.md").touch()
    rebuilt = resource_to_node(resource, tmp_path)
    items = rebuilt.iter_activates_items()
    assert len(items) == 1
    dep_name, overrides = items[0]
    assert dep_name == "specialist"
    assert overrides["mode"] == "async"


def test_node_to_resource_reads_few_shot_content(tmp_path: Path) -> None:
    few_shots_dir = tmp_path / "few_shots"
    few_shots_dir.mkdir()
    (few_shots_dir / "traj.yaml").write_text("- human: hi\n- agent: hello")
    node = AgentNode(
        name="alpha",
        description="d",
        system_prompt="You are alpha.",
        agent_dir=tmp_path,
        source_path=tmp_path / "agents" / "alpha.md",
        few_shots=["traj.yaml"],
    )
    resource = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=few_shots_dir,
        context_cache={},
        var_callable=VarCallable({}),
    )
    assert resource.few_shots == ["- human: hi\n- agent: hello"]


# ---------------------------------------------------------------------------
# _collect_skills
# ---------------------------------------------------------------------------


def test_collect_skills_local(tmp_path: Path) -> None:
    skills_dir = tmp_path / ".agents" / "skills"
    skill_dir = skills_dir / "my-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: My Skill\ndescription: desc\n---\n\nContent here.")

    skills = _collect_skills([skills_dir], tmp_path / "external", package_root=tmp_path)
    assert len(skills) == 1
    s = skills[0]
    assert s.name == "My Skill"
    assert s.source == "local"
    assert s.path == "/.agents/skills/my-skill/"
    assert "Content here" in s.content


def test_collect_skills_external(tmp_path: Path) -> None:
    ext_dir = tmp_path / "external" / "mymod" / ".claude" / "skills" / "ext-skill"
    ext_dir.mkdir(parents=True)
    (ext_dir / "SKILL.md").write_text("---\nname: Ext Skill\n---\n\nExt content.")

    skills = _collect_skills([tmp_path / ".agents" / "skills"], tmp_path / "external", package_root=tmp_path)
    assert len(skills) == 1
    s = skills[0]
    assert s.source == "mymod"
    assert s.path == "/external/mymod/.claude/skills/ext-skill/"


def test_collect_skills_missing_dirs_returns_empty(tmp_path: Path) -> None:
    skills = _collect_skills([tmp_path / "nonexistent"], tmp_path / "also_nonexistent", package_root=tmp_path)
    assert skills == []


def test_collect_skills_multiple_roots(tmp_path: Path) -> None:
    root_a = tmp_path / ".agents" / "skills"
    root_b = tmp_path / "vendor" / "skills"
    (root_a / "skill-a").mkdir(parents=True)
    (root_a / "skill-a" / "SKILL.md").write_text("---\nname: Skill A\n---\n\nA.")
    (root_b / "skill-b").mkdir(parents=True)
    (root_b / "skill-b" / "SKILL.md").write_text("---\nname: Skill B\n---\n\nB.")

    skills = _collect_skills([root_a, root_b], tmp_path / "external", package_root=tmp_path)
    paths = {s.path for s in skills}
    assert paths == {"/.agents/skills/skill-a/", "/vendor/skills/skill-b/"}


def test_collect_skills_duplicate_virtual_path_keeps_first(tmp_path: Path) -> None:
    root_a = tmp_path / ".agents" / "skills"
    (root_a / "dup-skill").mkdir(parents=True)
    (root_a / "dup-skill" / "SKILL.md").write_text("---\nname: First\n---\n\nFirst.")

    skills = _collect_skills([root_a, root_a], tmp_path / "external", package_root=tmp_path)
    assert len(skills) == 1
    assert skills[0].name == "First"


def test_collect_skills_root_equals_package_root(tmp_path: Path) -> None:
    """A skills root at the project root itself must not yield a malformed "/./slug/" path."""
    (tmp_path / "root-skill").mkdir(parents=True)
    (tmp_path / "root-skill" / "SKILL.md").write_text("---\nname: Root Skill\n---\n\nR.")

    skills = _collect_skills([tmp_path], tmp_path / "external", package_root=tmp_path)
    assert len(skills) == 1
    assert skills[0].path == "/root-skill/"


# ---------------------------------------------------------------------------
# WritableManifest serialisation roundtrip
# ---------------------------------------------------------------------------


def test_writable_manifest_json_roundtrip(tmp_path: Path) -> None:
    manifest = _minimal_manifest(
        agents={
            "alpha": AgentResource(
                unique_id="agent.proj.alpha",
                name="alpha",
                description="does things",
                source_path="agents/alpha.md",
                system_prompt="You are alpha.",
                tools=["mcp__tool"],
            )
        }
    )
    json_str = manifest.model_dump_json(indent=2)
    loaded = WritableManifest.model_validate_json(json_str)
    assert loaded.agents["alpha"].name == "alpha"
    assert loaded.metadata.schema_version == "v2"
    assert loaded.agents["alpha"].tools == ["mcp__tool"]


def test_writable_manifest_json_roundtrip_preserves_tags(tmp_path: Path) -> None:
    manifest = _minimal_manifest(
        agents={
            "a": AgentResource(
                unique_id="agent.proj.a",
                name="a",
                description="d",
                source_path="agents/a.md",
                system_prompt="p",
                tags=["z", "y"],
            )
        }
    )
    loaded = WritableManifest.model_validate_json(manifest.model_dump_json())
    assert loaded.agents["a"].tags == ["z", "y"]


def test_write_manifest_creates_file(tmp_path: Path) -> None:
    manifest = _minimal_manifest()
    out = tmp_path / "target" / "manifest.json"
    result = write_manifest(manifest, out)
    assert result == out
    assert out.is_file()
    data = json.loads(out.read_text())
    assert data["metadata"]["schema_version"] == "v2"


def test_write_manifest_keeps_the_old_manifest_readable_until_the_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``abt watch`` dispatches share ``target/manifest.json``; a reader must never see it truncated."""
    import os

    out = tmp_path / "target" / "manifest.json"
    write_manifest(_minimal_manifest(), out)
    old = out.read_bytes()
    seen_at_replace: list[bytes] = []
    real_replace = os.replace

    def spy(src: object, dst: object) -> None:
        seen_at_replace.append(Path(str(dst)).read_bytes())
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    write_manifest(_minimal_manifest(), out)

    assert seen_at_replace == [old]
    assert json.loads(out.read_text())["metadata"]["schema_version"] == "v2"


def test_write_manifest_closes_a_world_readable_manifest(tmp_path: Path) -> None:
    """The manifest holds every prompt and resolved context body: a copy left ``0644`` by an older abt is closed."""
    out = tmp_path / "target" / "manifest.json"
    write_manifest(_minimal_manifest(), out)
    out.chmod(0o644)

    write_manifest(_minimal_manifest(), out)

    assert out.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# compile_manifest (integration-style, uses filesystem)
# ---------------------------------------------------------------------------


def test_compile_manifest_empty_project(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    manifest = compile_manifest(tmp_path)
    assert manifest.agents == {}
    assert manifest.parent_map == {}
    assert manifest.child_map == {}
    assert manifest.mcps == []
    assert manifest.contexts == []
    assert manifest.test_suites == []
    assert isinstance(manifest.metadata.default_model, str)
    assert manifest.metadata.schema_version == "v2"
    assert manifest.metadata.project_name == tmp_path.name


def test_compile_manifest_includes_tags_on_resources(tmp_path: Path) -> None:
    _write_agent(tmp_path, "t1.md", tags=["alpha", "beta"])
    m = compile_manifest(tmp_path)
    assert m.agents["t1"].tags == ["alpha", "beta"]


def test_enrich_manifest_for_docs_populates_test_suites(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "suite.yaml").write_text(
        "agents:\n"
        "  - agent: my_agent\n"
        "    tests:\n"
        "      - name: t1\n"
        "        prompt: hello\n"
        "        says: [Must be polite.]\n",
        encoding="utf-8",
    )
    _write_agent(tmp_path, "my_agent.md", description="agent")
    m = compile_manifest(tmp_path)
    out = enrich_manifest_for_docs(m, tmp_path)
    assert len(out.test_suites) == 1
    assert out.test_suites[0].agent == "my_agent"
    tc = out.test_suites[0].tests[0]
    assert tc.name == "t1"
    assert (tc.assertions[0].type, tc.assertions[0].criteria) == ("says", "Must be polite.")
    assert tc.assertions[0].temperature is None


def test_enrich_manifest_merges_same_agent_across_files(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "a.yaml").write_text(
        "agents:\n"
        "  - agent: my_agent\n"
        "    tests:\n"
        "      - name: t1\n"
        "        prompt: hello\n"
        "        says: [First file.]\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "b.yaml").write_text(
        "agents:\n"
        "  - agent: my_agent\n"
        "    tests:\n"
        "      - name: t2\n"
        "        prompt: hi\n"
        "        says: [Second file.]\n",
        encoding="utf-8",
    )
    _write_agent(tmp_path, "my_agent.md", description="agent")
    m = compile_manifest(tmp_path)
    out = enrich_manifest_for_docs(m, tmp_path)
    assert len(out.test_suites) == 1
    assert out.test_suites[0].agent == "my_agent"
    names = [tc.name for tc in out.test_suites[0].tests]
    assert names == ["t1", "t2"]


def test_build_data_from_manifest_includes_tests_on_agent() -> None:
    ar = AgentResource(
        unique_id="agent.p.alpha",
        name="alpha",
        description="d",
        source_path="agents/a.md",
        system_prompt="You are a.",
    )
    m = _minimal_manifest(agents={"alpha": ar}).model_copy(
        update={
            "test_suites": [
                AgentTestSuiteManifest(
                    agent="alpha",
                    tests=[
                        SuiteCaseRecord(
                            name="t1",
                            prompt="p",
                            assertions=[
                                JudgeAssertionRecord(
                                    type="says",
                                    criteria="c",
                                    model_id="m1",
                                    temperature=0.1,
                                )
                            ],
                        )
                    ],
                )
            ]
        }
    )
    data = build_data_from_manifest(m)
    agent_doc = next(a for a in data["agents"] if a["name"] == "alpha")
    assert len(agent_doc["tests"]) == 1
    assert agent_doc["tests"][0]["name"] == "t1"
    assert agent_doc["tests"][0]["assertions"][0]["model_id"] == "m1"
    assert agent_doc["tests"][0]["assertions"][0]["temperature"] == 0.1


def test_build_data_from_manifest_tests_payload_merges_duplicate_agent_entries() -> None:
    """Docs JSON should list every test case even if manifest has multiple rows per agent."""
    ar = AgentResource(
        unique_id="agent.p.alpha",
        name="alpha",
        description="d",
        source_path="agents/a.md",
        system_prompt="You are a.",
    )
    m = _minimal_manifest(agents={"alpha": ar}).model_copy(
        update={
            "test_suites": [
                AgentTestSuiteManifest(
                    agent="alpha",
                    tests=[
                        SuiteCaseRecord(
                            name="t1",
                            prompt="p1",
                            assertions=[
                                JudgeAssertionRecord(
                                    type="says",
                                    criteria="c1",
                                    model_id="m1",
                                    temperature=0.1,
                                )
                            ],
                        )
                    ],
                ),
                AgentTestSuiteManifest(
                    agent="alpha",
                    tests=[
                        SuiteCaseRecord(
                            name="t2",
                            prompt="p2",
                            assertions=[
                                JudgeAssertionRecord(
                                    type="says",
                                    criteria="c2",
                                    model_id="m2",
                                    temperature=0.2,
                                )
                            ],
                        )
                    ],
                ),
            ]
        }
    )
    data = build_data_from_manifest(m)
    agent_doc = next(a for a in data["agents"] if a["name"] == "alpha")
    assert len(agent_doc["tests"]) == 2
    assert [t["name"] for t in agent_doc["tests"]] == ["t1", "t2"]


def test_effective_lazy_context_cli_overrides_env(monkeypatch) -> None:
    from abt.infra.config.settings import reset_settings

    monkeypatch.setenv("ABT_LAZY_CONTEXT", "1")
    reset_settings()
    assert effective_lazy_context(None) is True
    assert effective_lazy_context(False) is False
    assert effective_lazy_context(True) is True
    monkeypatch.delenv("ABT_LAZY_CONTEXT", raising=False)
    reset_settings()
    assert effective_lazy_context(None) is False


def test_lazy_context_skips_re_materialize(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ABT_LAZY_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "context").mkdir(parents=True)
    (tmp_path / "context" / "cx.md").write_text("cx body", encoding="utf-8")
    _write_agent(tmp_path, "a.md", description="a", body="You are a {{ context.local('cx') }}")
    compile_manifest(tmp_path, lazy=False)
    marker = tmp_path / "target" / "context" / "marker.txt"
    marker.write_text("keep-me", encoding="utf-8")
    compile_manifest(tmp_path, lazy=True)
    assert marker.read_text(encoding="utf-8") == "keep-me"
    compile_manifest(tmp_path, lazy=False)
    assert not marker.is_file()


def test_lazy_context_re_materializes_when_expected_md_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ABT_LAZY_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "context").mkdir(parents=True)
    (tmp_path / "context" / "cx.md").write_text("cx body", encoding="utf-8")
    _write_agent(tmp_path, "a.md", description="a", body="You are a {{ context.local('cx') }}")
    compile_manifest(tmp_path, lazy=False)
    cx_path = tmp_path / "target" / "context" / "local" / "cx.md"
    assert cx_path.is_file()
    cx_path.unlink()
    marker = tmp_path / "target" / "context" / "marker.txt"
    marker.write_text("gone-after-remat", encoding="utf-8")
    compile_manifest(tmp_path, lazy=True)
    assert cx_path.is_file()
    assert cx_path.read_text(encoding="utf-8") == "cx body"
    assert not marker.is_file()


def test_compile_manifest_single_agent(tmp_path: Path) -> None:
    _write_agent(tmp_path, "my-agent.md", description="A test agent", tools=["mc__search"])
    (tmp_path / "mcps").mkdir()
    (tmp_path / "mcps" / "mc.json").write_text('{"url": "https://mc.example/mcp"}', encoding="utf-8")
    manifest = compile_manifest(tmp_path)
    assert "my-agent" in manifest.agents
    ar = manifest.agents["my-agent"]
    assert ar.description == "A test agent"
    assert ar.tools == ["mc__search"]
    assert ar.system_prompt == "You are my-agent"
    assert [m.name for m in manifest.mcps] == ["mc"]
    assert manifest.contexts == []
    assert isinstance(manifest.metadata.default_model, str)


def test_compile_manifest_dag_maps(tmp_path: Path) -> None:
    _write_agent(
        tmp_path,
        "supervisor.md",
        description="boss",
        body="You are supervisor. Delegates to `worker`.",
        needs=["worker"],
    )
    _write_agent(tmp_path, "worker.md", description="worker")
    manifest = compile_manifest(tmp_path)
    assert manifest.parent_map["supervisor"] == ["worker"]
    assert manifest.child_map["worker"] == ["supervisor"]
    assert manifest.parent_map["worker"] == []
    assert manifest.child_map["supervisor"] == []


def test_compile_manifest_invalid_dep_raises(tmp_path: Path) -> None:
    _write_agent(tmp_path, "a.md", description="a", needs=["missing"])
    with pytest.raises(ManifestError):
        compile_manifest(tmp_path)


def test_compile_manifest_cycle_raises(tmp_path: Path) -> None:
    _write_agent(tmp_path, "a.md", description="a", needs=["b"])
    _write_agent(tmp_path, "b.md", description="b", needs=["a"])
    with pytest.raises(ManifestError):
        compile_manifest(tmp_path)


def test_compile_manifest_includes_skills(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    skill_dir = tmp_path / ".abt" / "skills" / "my-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: My Skill\n---\n\nContent.")
    manifest = compile_manifest(tmp_path)
    assert any(s.name == "My Skill" for s in manifest.skills)


def test_compile_manifest_fails_on_missing_mcp_env_var(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "mcps" / "github.json").write_text(
        '{"type":"http","url":"https://example.com/mcp",'
        '"headers":{"Authorization":"Bearer {{ env_var(\'MISSING_TOKEN\') }}"}}'
    )
    _write_agent(tmp_path, "agent.md")
    monkeypatch.delenv("MISSING_TOKEN", raising=False)

    with pytest.raises(ValueError, match="MCP source validation failed"):
        compile_manifest(tmp_path, live=True)


# ---------------------------------------------------------------------------
# live compile + enrich_manifest_for_docs
# ---------------------------------------------------------------------------


def test_compile_manifest_populates_docs_metadata(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    _write_agent(tmp_path, "agent.md")

    def _fake_collect_mcps(*, tools_by_source: dict[str, list[dict[str, str]]] | None = None) -> list[McpResource]:
        tools = [
            McpToolInfo(name=t["name"], description=t.get("description", ""))
            for t in (tools_by_source or {}).get("github", [])
        ]
        if tools:
            return [McpResource(name="github", transport="http", url="https://mcp.example", tools=tools)]
        return [McpResource(name="github", transport="http", url="https://mcp.example")]

    monkeypatch.setattr("abt.artifacts.compile_workflow.phase_finalize._collect_mcps", _fake_collect_mcps)
    monkeypatch.setattr(
        "abt.mcps.registry.configure_mcp_sources",
        lambda _sources_dir, *, clear_existing=False, registry=None, project_root=None: None,
    )
    monkeypatch.setattr("abt.mcps.registry.mcp_registry.validate_sources_strict", lambda only=None: None)
    monkeypatch.setattr(
        "abt.mcps.registry.mcp_registry.discover_all_tools",
        lambda only=None: {"github": [{"name": "list_pull_requests", "description": "List PRs"}]},
    )
    monkeypatch.setattr(
        "abt.runtime_context.get_profile",
        lambda: SimpleNamespace(model_id="anthropic.claude-sonnet"),
    )

    manifest = compile_manifest(tmp_path, live=True)
    assert manifest.mcps[0].name == "github"
    assert manifest.mcps[0].url == "https://mcp.example"
    assert manifest.mcps[0].tools[0].name == "list_pull_requests"
    assert manifest.contexts == []
    assert manifest.metadata.default_model == "anthropic.claude-sonnet"


def test_enrich_manifest_for_docs_is_noop(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    _write_agent(tmp_path, "agent.md")
    base_manifest = compile_manifest(tmp_path)
    enriched = enrich_manifest_for_docs(base_manifest, tmp_path)
    assert enriched == base_manifest


# ---------------------------------------------------------------------------
# build_data_from_manifest
# ---------------------------------------------------------------------------


def test_build_data_from_manifest_structure() -> None:
    manifest = _minimal_manifest(
        agents={
            "alpha": AgentResource(
                unique_id="agent.proj.alpha",
                name="alpha",
                description="does things",
                source_path="agents/alpha.md",
                system_prompt="You are alpha.",
            )
        }
    )
    data = build_data_from_manifest(manifest)
    assert "agents" in data
    assert "skills" in data
    assert "mcps" in data
    assert data["python_tools"] == []
    assert "contexts" in data
    assert len(data["agents"]) == 1
    agent = data["agents"][0]
    assert agent["name"] == "alpha"
    assert agent["description"] == "does things"
    assert agent["tags"] == []
    assert agent["used_context"] == []
    assert data["all_tags"] == []
    assert agent["retrievers"] == []
    assert agent["transformers"] == []
    assert agent["approvals"] == {"present": False}


def test_build_data_from_manifest_tags_and_all_tags() -> None:
    manifest = _minimal_manifest(
        agents={
            "a": AgentResource(
                unique_id="agent.proj.a",
                name="a",
                description="d",
                source_path="agents/a.md",
                system_prompt="p",
                tags=["z", "shared"],
            ),
            "b": AgentResource(
                unique_id="agent.proj.b",
                name="b",
                description="d",
                source_path="agents/b.md",
                system_prompt="p",
                tags=["shared"],
            ),
        }
    )
    data = build_data_from_manifest(manifest)
    assert data["all_tags"] == ["shared", "z"]
    by_name = {a["name"]: a for a in data["agents"]}
    assert by_name["a"]["tags"] == ["z", "shared"]
    assert by_name["b"]["tags"] == ["shared"]


def test_make_agent_doc_includes_meta() -> None:
    ar = AgentResource(
        unique_id="agent.proj.test",
        name="test",
        description="d",
        source_path="agents/test.md",
        system_prompt="p",
        meta={"team": "growth"},
    )
    manifest = _minimal_manifest(agents={"test": ar})
    doc = _make_agent_doc(
        manifest,
        default_model=None,
        ar=ar,
        skills_by_path={},
        tests_by_agent={},
        context_names_by_agent={},
        approvals_catalog={},
        project_default_resource_name=None,
        workflow_memberships_by_agent={},
    )
    assert doc["meta"] == {"team": "growth"}


def test_build_data_from_manifest_workflow_memberships_resolution() -> None:
    """``workflow_memberships`` is derived from ``workflows/*.yaml`` topology only —
    never from ``activates``/``child_map`` (tool delegation). An agent with an ``activates`` entry but zero
    workflow membership must report an empty ``workflow_memberships`` list, and a real workflow edge must show up as
    predecessor/successor + 1-based step position on both ends.
    """
    from abt.workflows import WorkflowResource
    from abt.workflows.schema import PlainEdge

    supervisor = AgentResource(
        unique_id="agent.p.sup",
        name="supervisor",
        description="supervisor",
        source_path="agents/supervisor.md",
        system_prompt="You supervise.",
        activates=[ActivatesRef(name="worker")],
    )
    worker = AgentResource(
        unique_id="agent.p.worker",
        name="worker",
        description="worker",
        source_path="agents/worker.md",
        system_prompt="You work.",
        tools=["mcp__tool"],
    )
    workflow = WorkflowResource(
        unique_id="workflow.test-project.chain",
        name="chain",
        edges=(PlainEdge(source="supervisor", target="worker"),),
        source_path="workflows/flow.yaml",
    )
    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents={"supervisor": supervisor, "worker": worker},
        parent_map={"supervisor": ["worker"], "worker": []},
        child_map={"supervisor": [], "worker": ["supervisor"]},
        workflows={"chain": workflow},
        skills=[],
        mcps=[],
        contexts=[],
    )
    data = build_data_from_manifest(manifest)
    sup_doc = next(a for a in data["agents"] if a["name"] == "supervisor")
    assert "upstream_activations" not in sup_doc
    assert "downstream_activations" not in sup_doc
    assert sup_doc["workflow_memberships"] == [
        {"workflow": "chain", "step": 1, "predecessors": [], "successors": ["worker"]}
    ]
    worker_doc = next(a for a in data["agents"] if a["name"] == "worker")
    assert worker_doc["workflow_memberships"] == [
        {"workflow": "chain", "step": 2, "predecessors": ["supervisor"], "successors": []}
    ]


def test_build_data_from_manifest_workflow_memberships_empty_when_not_in_any_workflow() -> None:
    """An agent absent from every workflow (e.g. a tool-delegation-only leaf) gets an empty
    ``workflow_memberships`` list."""
    lonely = AgentResource(
        unique_id="agent.p.lonely",
        name="lonely",
        description="lonely",
        source_path="agents/lonely.md",
        system_prompt="I am not in any workflow.",
    )
    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents={"lonely": lonely},
        parent_map={"lonely": []},
        child_map={"lonely": []},
        skills=[],
        mcps=[],
        contexts=[],
    )
    data = build_data_from_manifest(manifest)
    lonely_doc = next(a for a in data["agents"] if a["name"] == "lonely")
    assert lonely_doc["workflow_memberships"] == []


def test_build_data_from_manifest_mcp_used_by() -> None:
    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="x",
            project_name="p",
        ),
        agents={
            "agent-a": AgentResource(
                unique_id="agent.p.agent-a",
                name="agent-a",
                description="a",
                source_path="agents/a.md",
                system_prompt="You are a.",
                tools=["montecarlo__search", "montecarlo__getTable"],
            )
        },
        parent_map={"agent-a": []},
        child_map={"agent-a": []},
        skills=[],
        mcps=[McpResource(name="montecarlo", transport="http", url="https://mc.example.com")],
        contexts=[],
    )
    data = build_data_from_manifest(manifest)
    mcp = data["mcps"][0]
    assert mcp["name"] == "montecarlo"
    assert "agent-a" in mcp["used_by"]


def test_compile_manifest_raises_when_mcps_path_is_a_file(tmp_path: Path) -> None:
    _write_agent(tmp_path, "solo.md", body="You.")
    (tmp_path / "mcps").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="must be a directory"):
        compile_manifest(tmp_path)


def test_build_data_from_manifest_python_tools(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "tools" / "greetings.py").write_text(
        "from langchain_core.tools import tool\n\n"
        "@tool\n"
        "def greet_user(name: str) -> str:\n"
        '    """Say hello to a user."""\n'
        "    return f'Hello, {name}!'\n",
        encoding="utf-8",
    )
    manifest = _minimal_manifest(
        agents={
            "greeter": AgentResource(
                unique_id="agent.p.greeter",
                name="greeter",
                description="greets",
                source_path="agents/greeter.md",
                system_prompt="You greet.",
                tools=["greet_user"],
            )
        }
    )
    data = build_data_from_manifest(manifest, project_root=tmp_path)
    by_name = {t["name"]: t for t in data["python_tools"]}
    assert "greet_user" in by_name
    assert "Say hello" in by_name["greet_user"]["description"]


def test_build_data_from_manifest_skips_python_tools_when_env_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ABT_DOCS_SKIP_PYTHON_TOOLS", "1")
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "tools" / "greetings.py").write_text(
        "from langchain_core.tools import tool\n\n"
        "@tool\n"
        "def greet_user(name: str) -> str:\n"
        '    """Say hello."""\n'
        "    return name\n",
        encoding="utf-8",
    )
    manifest = _minimal_manifest()
    data = build_data_from_manifest(manifest, project_root=tmp_path)
    assert data["python_tools"] == []


def test_build_data_from_manifest_mcp_tools() -> None:
    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="x",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[
            McpResource(
                name="github",
                transport="http",
                url="https://github.example.com/mcp",
                tools=[
                    McpToolInfo(name="list_pull_requests", description="List pull requests"),
                    McpToolInfo(name="search_code", description="Search code"),
                ],
            )
        ],
        contexts=[],
    )
    data = build_data_from_manifest(manifest)
    mcp = data["mcps"][0]
    assert [t["name"] for t in mcp["tools"]] == ["list_pull_requests", "search_code"]


def test_build_data_from_manifest_few_shots_labeled() -> None:
    ar = AgentResource(
        unique_id="agent.p.a",
        name="a",
        description="d",
        source_path="agents/a.md",
        system_prompt="You are a.",
        few_shots=["- human: ping\n- agent: pong", "- human: hi\n- agent: hello"],
    )
    manifest = _minimal_manifest(agents={"a": ar})
    data = build_data_from_manifest(manifest)
    agent = data["agents"][0]
    assert len(agent["few_shots"]) == 2
    assert agent["few_shots"][0]["label"] == "Trajectory 1"
    assert agent["few_shots"][1]["label"] == "Trajectory 2"


# ---------------------------------------------------------------------------
# load_manifest
# ---------------------------------------------------------------------------


def test_load_manifest_roundtrip(tmp_path: Path) -> None:
    manifest = _minimal_manifest(
        agents={
            "alpha": AgentResource(
                unique_id="agent.proj.alpha",
                name="alpha",
                description="does things",
                source_path="agents/alpha.md",
                system_prompt="You are alpha.",
                tools=["mcp__tool"],
            )
        }
    )
    out = tmp_path / "manifest.json"
    write_manifest(manifest, out)
    loaded = load_manifest(out)
    assert loaded.agents["alpha"].name == "alpha"
    assert loaded.agents["alpha"].tools == ["mcp__tool"]
    assert loaded.metadata.schema_version == "v2"


def test_load_manifest_matches_model_validate_json(tmp_path: Path) -> None:
    manifest = _minimal_manifest()
    out = tmp_path / "manifest.json"
    write_manifest(manifest, out)
    raw = out.read_text(encoding="utf-8")
    from_validate_json = WritableManifest.model_validate_json(raw)
    from_load = load_manifest(out)
    assert from_load == from_validate_json


# ---------------------------------------------------------------------------
# resource_to_node
# ---------------------------------------------------------------------------


def test_resource_to_node_basic(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "my-agent.md").touch()
    resource = AgentResource(
        unique_id="agent.proj.my-agent",
        name="my-agent",
        description="does things",
        source_path="agents/my-agent.md",
        model_id="claude-3",
        temperature=0.5,
        tools=["mcp__tool"],
        skills=["/.agents/skills/foo/"],
        system_prompt="You are an expert.",
    )
    node = resource_to_node(resource, tmp_path)
    assert node.name == "my-agent"
    assert node.model_id == "claude-3"
    assert node.temperature == 0.5
    assert node.tools == ["mcp__tool"]
    assert node.skills == ["/.agents/skills/foo/"]
    assert node.system_prompt == "You are an expert."
    assert node.source_path == (tmp_path / "agents" / "my-agent.md").resolve()
    assert node.few_shots is None
    assert node.tags == []


def test_resource_to_node_preserves_tags(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "x.md").touch()
    resource = AgentResource(
        unique_id="agent.proj.x",
        name="x",
        description="d",
        source_path="agents/x.md",
        system_prompt="p",
        tags=["one", "two"],
    )
    node = resource_to_node(resource, tmp_path)
    assert node.tags == ["one", "two"]


def test_resource_to_node_activates_with_overrides(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "supervisor.md").touch()
    resource = AgentResource(
        unique_id="agent.proj.supervisor",
        name="supervisor",
        description="orchestrates",
        source_path="agents/supervisor.md",
        system_prompt="You supervise.",
        activates=[ActivatesRef(name="worker", model_id_override="fast", temperature_override=0.1)],
    )
    node = resource_to_node(resource, tmp_path)
    items = node.iter_activates_items()
    assert len(items) == 1
    dep_name, overrides = items[0]
    assert dep_name == "worker"
    assert overrides["model_id"] == "fast"
    assert overrides["temperature"] == 0.1


def test_resource_to_node_raw_system_prompt_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "agent.md").touch()
    resource = AgentResource(
        unique_id="agent.proj.agent",
        name="agent",
        description="d",
        source_path="agents/agent.md",
        raw_system_prompt="Raw body with {{ context.local('x') }}",
        system_prompt="compiled",
    )
    node = resource_to_node(resource, tmp_path)
    assert node.raw_system_prompt == "Raw body with {{ context.local('x') }}"


def test_resource_to_node_activates_no_overrides(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "sup.md").touch()
    resource = AgentResource(
        unique_id="agent.proj.sup",
        name="sup",
        description="d",
        source_path="agents/sup.md",
        system_prompt="You are sup.",
        activates=[ActivatesRef(name="worker")],
    )
    node = resource_to_node(resource, tmp_path)
    items = node.iter_activates_items()
    assert len(items) == 1
    dep_name, overrides = items[0]
    assert dep_name == "worker"
    assert overrides == {}
