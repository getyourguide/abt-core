"""Tests for runtime config scanning from compiled manifests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from abt.artifacts import (
    ActivatesRef,
    AgentResource,
    ManifestMetadata,
    WritableManifest,
)
from abt.runtime import config_scanner


@pytest.fixture(autouse=True)
def _patch_runtime_deps(monkeypatch):
    """scan_agent_configs_from_manifest resolves runtime paths at registration time."""
    monkeypatch.setattr(config_scanner, "get_package_root", lambda: Path("/tmp"))
    monkeypatch.setattr("abt.runtime.base.discover_tools", lambda: {})
    monkeypatch.setattr("abt.mcps.registry.mcp_registry.aload_tools", lambda *a, **k: [])


def _minimal_manifest(agents: dict[str, AgentResource] | None = None, **dag) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents=agents or {},
        parent_map=dag.get("parent_map", {}),
        child_map=dag.get("child_map", {}),
        skills=[],
        mcps=[],
        contexts=[],
    )


def _agent_resource(name: str, *, description: str = "d", system_prompt: str = "prompt", **kwargs) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.test.{name}",
        name=name,
        description=description,
        source_path=f"agents/{name}.md",
        system_prompt=system_prompt,
        **kwargs,
    )


def _write_agent_md(
    agents_dir: Path, rel_file: str, *, name: str | None = None, body: str = "prompt", **frontmatter
) -> None:
    md_path = agents_dir / rel_file
    md_path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"description": "d"}
    if name is not None:
        fm["name"] = name
    fm.update(frontmatter)
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body
    md_path.write_text(text)


def test_scan_discovers_multiple_agents(tmp_path):
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "alpha.md").touch()
    (tmp_path / "agents" / "beta.md").touch()
    manifest = _minimal_manifest(
        agents={
            "alpha": _agent_resource("alpha"),
            "beta": _agent_resource("beta"),
        },
        parent_map={"alpha": [], "beta": []},
        child_map={"alpha": [], "beta": []},
    )
    factories = config_scanner.scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
    assert set(factories.keys()) == {"alpha", "beta"}


def test_scan_from_manifest_with_pre_loaded_few_shots(tmp_path):
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "agent.md").touch()
    manifest = _minimal_manifest(
        agents={
            "agent": _agent_resource("agent", few_shots=["- human: hi\n- agent: hello"]),
        },
        parent_map={"agent": []},
        child_map={"agent": []},
    )
    factories = config_scanner.scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
    assert "agent" in factories


def test_delegation_compiled_subagent_applies_dep_overrides(tmp_path, monkeypatch):
    (tmp_path / "agents").mkdir()
    for name in ("parent", "child", "grandchild"):
        (tmp_path / "agents" / f"{name}.md").touch()

    captured_inner_cfg = None

    def _fake_create_agent_from_config(cfg, *, run_results_dir=None):
        del run_results_dir
        nonlocal captured_inner_cfg
        captured_inner_cfg = cfg
        return {"runnable": cfg}

    monkeypatch.setattr("abt.runtime.create_agent_from_config", _fake_create_agent_from_config)

    manifest = _minimal_manifest(
        agents={
            "parent": _agent_resource(
                "parent",
                mode="deepagent",
                activates=[
                    ActivatesRef(
                        name="child",
                        model_id_override="override-model",
                        temperature_override=0.77,
                    )
                ],
            ),
            "child": _agent_resource(
                "child", model_id="base-model", temperature=0.2, activates=[ActivatesRef(name="grandchild")]
            ),
            "grandchild": _agent_resource("grandchild"),
        },
        parent_map={"parent": ["child"], "child": ["grandchild"], "grandchild": []},
        child_map={"parent": [], "child": ["parent"], "grandchild": ["child"]},
    )
    factories = config_scanner.scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
    rr = tmp_path / "target" / "run_results"
    cfg = asyncio.run(factories["parent"](rr))

    assert len(cfg.subagents) == 1
    assert captured_inner_cfg is not None
    assert captured_inner_cfg.model_id == "override-model"
    assert captured_inner_cfg.model_kwargs.get("temperature") == 0.77


def test_resolve_skills_none_is_opt_in_empty(tmp_path):
    """Lean-by-default: missing ``skills`` in agent YAML means no skills loaded."""
    from abt.runtime.tooling_resolver import ToolingResolver

    sources, allow = ToolingResolver.resolve_skills(
        None,
        "agent_without_skills",
        package_root=tmp_path,
        skill_run_results_dir=tmp_path / "ws",
    )
    assert sources == []
    assert allow is None


def test_resolve_skills_non_list_raises_value_error(tmp_path):
    from abt.runtime.tooling_resolver import ToolingResolver

    with pytest.raises(ValueError, match="must be a list of strings"):
        ToolingResolver.resolve_skills(
            "not-a-list",  # type: ignore[arg-type]
            "bad_agent",
            package_root=tmp_path,
            skill_run_results_dir=tmp_path / "ws",
        )


def test_scan_from_manifest_empty_returns_empty(tmp_path):
    manifest = _minimal_manifest()
    factories = config_scanner.scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
    assert factories == {}


def test_scan_from_manifest_type_error_on_wrong_type():
    with pytest.raises(TypeError, match="Expected WritableManifest"):
        config_scanner.scan_agent_configs_from_manifest({"not": "a manifest"})


def test_scan_from_manifest_uses_project_root_for_few_shots_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = _minimal_manifest(
        agents={"agent": _agent_resource("agent")},
        parent_map={"agent": []},
        child_map={"agent": []},
    )
    captured: dict[str, Path] = {}

    def _fake_make_config_factory(
        name,
        node,
        nodes,
        *,
        few_shots_dir,
        project_root,
        runtime_no_file_tools_prompt_by_name=None,
        project_config=None,
        new_tools_registry=None,
        pre_loaded_few_shots_by_name=None,
    ):
        del (
            project_config,
            new_tools_registry,
            name,
            node,
            nodes,
            project_root,
            pre_loaded_few_shots_by_name,
            runtime_no_file_tools_prompt_by_name,
        )
        captured["few_shots_dir"] = few_shots_dir

        async def _factory(_run_results_dir=None):
            return None

        return _factory

    monkeypatch.setenv("ABT_PROJECT_ROOT", str(Path("/tmp/unrelated-project-root")))
    monkeypatch.delenv("ABT_FEW_SHOTS_DIR", raising=False)
    monkeypatch.setattr(config_scanner, "_make_config_factory", _fake_make_config_factory)

    config_scanner.scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
    assert captured["few_shots_dir"] == (tmp_path / "few_shots").resolve()
