"""Consumers must refuse a not-fully-compiled agent instead of crashing or faking one."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts.models import AgentResource, ManifestMetadata, WritableManifest
from abt.exceptions import AbtError

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


@pytest.fixture(autouse=True)
def _patch_runtime_deps(monkeypatch):
    """scan_agent_configs_from_manifest resolves runtime paths at registration time."""
    from abt.runtime import config_scanner

    monkeypatch.setattr(config_scanner, "get_package_root", lambda: Path("/tmp"))
    monkeypatch.setattr("abt.runtime.base.discover_tools", lambda: {})
    monkeypatch.setattr("abt.mcps.registry.mcp_registry.aload_tools", lambda *a, **k: [])


def _agent(name: str, **kw) -> AgentResource:
    base: dict = {
        "unique_id": f"agent.test.{name}",
        "name": name,
        "description": "d",
        "source_path": f"agents/{name}.md",
        "system_prompt": f"You are {name}.",
    }
    base.update(kw)
    return AgentResource(**base)


def partial_manifest() -> WritableManifest:
    """A manifest as a selective compile now produces it: alpha compiled, beta hollow."""
    alpha = _agent("alpha", runtime_system_prompt="You are alpha.")
    beta = _agent("beta", compiled=False, system_prompt="", runtime_system_prompt="")
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="test-project",
        ),
        agents={"alpha": alpha, "beta": beta},
        parent_map={"alpha": [], "beta": []},
        child_map={"alpha": [], "beta": []},
        skills=[],
        mcps=[],
        contexts=[],
        test_suites=[],
    )


def test_scan_registers_a_factory_for_every_agent(tmp_path: Path) -> None:
    from abt.runtime.config_scanner import scan_agent_configs_from_manifest

    factories = scan_agent_configs_from_manifest(partial_manifest(), project_root=tmp_path)
    assert set(factories) == {"alpha", "beta"}


async def test_not_compiled_agent_factory_refuses(tmp_path: Path) -> None:
    from abt.runtime.config_scanner import scan_agent_configs_from_manifest

    factories = scan_agent_configs_from_manifest(partial_manifest(), project_root=tmp_path)
    with pytest.raises(AbtError) as excinfo:
        await factories["beta"](None)
    assert excinfo.value.code == "E_AGENT_NOT_COMPILED"
    assert "beta" in str(excinfo.value)


def test_scan_does_not_crash_on_hollow_agents(tmp_path: Path) -> None:
    # Before this change, resource_to_node() raised a raw pydantic ValidationError
    # here ("system_prompt must be non-empty") for every hollow agent.
    from abt.runtime.config_scanner import scan_agent_configs_from_manifest

    scan_agent_configs_from_manifest(partial_manifest(), project_root=tmp_path)


def test_doctor_skips_not_compiled_agents(tmp_path: Path) -> None:
    from abt.doctor.engine import DoctorEngine

    report = DoctorEngine(project_root=tmp_path).run(partial_manifest())
    assert "beta" not in report.agent_names_checked
    assert "alpha" in report.agent_names_checked


def test_workflow_preflight_rejects_not_compiled_node() -> None:
    from abt.commands.dispatch_run.workflow_phase import _preflight_workflow_agents
    from abt.exceptions import RuntimeExecutionError

    with pytest.raises(RuntimeExecutionError) as excinfo:
        _preflight_workflow_agents("flow", ["alpha", "beta"], partial_manifest())
    assert excinfo.value.code == "E_AGENT_NOT_COMPILED"
    assert "beta" in str(excinfo.value)


def test_workflow_preflight_rejects_unknown_node() -> None:
    from abt.commands.dispatch_run.workflow_phase import _preflight_workflow_agents
    from abt.exceptions import RuntimeExecutionError

    with pytest.raises(RuntimeExecutionError) as excinfo:
        _preflight_workflow_agents("flow", ["alpha", "ghost"], partial_manifest())
    assert excinfo.value.code == "E_UNKNOWN_AGENT"
    assert "ghost" in str(excinfo.value)


def test_workflow_preflight_passes_when_all_compiled() -> None:
    from abt.commands.dispatch_run.workflow_phase import _preflight_workflow_agents

    _preflight_workflow_agents("flow", ["alpha"], partial_manifest())


def test_workflow_preflight_skips_source_nodes() -> None:
    """Source nodes should not raise E_UNKNOWN_AGENT."""
    from abt.artifacts.models import SourceResource
    from abt.commands.dispatch_run.workflow_phase import _preflight_workflow_agents

    manifest = partial_manifest()
    # Add a source to the manifest
    source = SourceResource(
        unique_id="source.test.my_source",
        name="my_source",
        type="test_type",
        description="Test source",
        credentials_ns="test",
        source_path="sources/my_source.yaml",
    )
    manifest.sources = {"my_source": source}

    # Provide node_kinds mapping to tell the preflight that my_source is a source node
    node_kinds = {"my_source": "source", "alpha": "agent"}
    # This should NOT raise E_UNKNOWN_AGENT for my_source
    _preflight_workflow_agents("flow", ["my_source", "alpha"], manifest, node_kinds=node_kinds)


def _write_agent(
    root: Path,
    filename: str,
    *,
    body: str,
    needs: list[str] | None = None,
    access: str = "public",  # public so the publish-strip assertion below is not vacuous
) -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm: dict = {"description": "desc", "access": access}
    if needs is not None:
        fm["subagents"] = needs
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body
    (agents_dir / filename).write_text(text, encoding="utf-8")


def test_every_consumer_survives_a_real_selective_compile(tmp_path: Path) -> None:
    """Compile a real project with `-s alpha`, then drive every manifest consumer over it.

    alpha needs helper (so helper is in the closure and compiled); beta is unrelated
    and stays hollow.
    """
    from abt.artifacts import compile_manifest

    _write_agent(tmp_path, "helper.md", body="You are helper.")
    _write_agent(tmp_path, "alpha.md", body="You are alpha.", needs=["helper"])
    _write_agent(tmp_path, "beta.md", body="You are beta.")

    manifest = compile_manifest(tmp_path, compile_selector="alpha")

    assert set(manifest.agents) == {"alpha", "helper", "beta"}
    assert manifest.agents["alpha"].is_runnable
    assert manifest.agents["helper"].is_runnable  # closure covers delegation edges
    assert not manifest.agents["beta"].is_runnable
    assert manifest.fully_compiled is False

    # 1. runtime registry: builds without crashing, every name present
    from abt.runtime.config_scanner import scan_agent_configs_from_manifest

    factories = scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
    assert set(factories) == {"alpha", "helper", "beta"}

    # 2. doctor: runs, skips the hollow agent
    from abt.doctor.engine import DoctorEngine

    report = DoctorEngine(project_root=tmp_path).run(manifest)
    assert "beta" not in report.agent_names_checked
    assert "alpha" in report.agent_names_checked

    # 3. publish surface: stripping never emits a hollow public agent
    from abt.publish.strip import strip_manifest_for_publish

    stripped = strip_manifest_for_publish(manifest)
    assert set(stripped["agents"]) == {"alpha", "helper"}
    for name, dumped in stripped["agents"].items():
        assert dumped["system_prompt"] or dumped["runtime_system_prompt"], name

    # 4. docs collector: builds its payload from the partial manifest without raising
    from abt.docs.collector import build_data_from_manifest

    data = build_data_from_manifest(manifest, project_root=tmp_path)
    assert {a["name"] for a in data["agents"]} == {"alpha", "helper", "beta"}

    # 5. compiled writer: no zero-byte file for the hollow agent
    from abt.artifacts.compiled_writer import write_compiled_files

    counts = write_compiled_files(manifest, tmp_path)
    assert counts["agents"] == 2
