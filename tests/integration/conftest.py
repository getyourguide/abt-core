from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest, compile_manifest
from abt.runtime.config_scanner import scan_agent_configs_from_manifest


def pytest_collection_modifyitems(config, items) -> None:
    if os.environ.get("ABT_INTEGRATION_TESTS") == "1":
        return
    skip = pytest.mark.skip(reason="Set ABT_INTEGRATION_TESTS=1 to run integration tests")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _integration_stub_mcp_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid live HTTP MCP tool discovery during integration tests (env placeholders: root conftest)."""
    from abt.mcps.registry import mcp_registry

    async def _noop_prefetch(*, timeout_seconds=30.0, only=None) -> None:
        return None

    monkeypatch.setattr(mcp_registry, "discover_all_tools", lambda only=None: {})
    monkeypatch.setattr(mcp_registry, "prefetch_all_sources", lambda timeout_seconds=30.0, only=None: None)
    monkeypatch.setattr(mcp_registry, "aprefetch_all_sources", _noop_prefetch)


@pytest.fixture(autouse=True)
def _clear_agent_workspace_dir_after_integration_test() -> None:
    """Bootstrap calls ``ProjectContext.apply_env()``, which sets AGENT_WORKSPACE_DIR for the process."""
    yield
    os.environ.pop("AGENT_WORKSPACE_DIR", None)


@pytest.fixture
def abt_repo_root() -> Path:
    """Repository root (contains ``pyproject.toml``). Use with subprocess ``uv run abt``."""
    return Path(__file__).resolve().parents[2]


@pytest.fixture
def type_smoke_root(abt_repo_root: Path) -> Path:
    return abt_repo_root / "tests" / "fixtures" / "stress_project"


@pytest.fixture(scope="session")
def type_smoke_manifest():
    """One compile of ``tests/fixtures/stress_project`` per session (read-only integration tests).

    Session-scoped fixtures run before function-scoped autouse fixtures, so we must set
    ABT_MOCK_EXTERNAL_CONTEXT and MONTECARLO_MCP_TOKEN (the latter normally supplied by
    ``tests/conftest.py``'s ``_stub_mcp_json_placeholder_env``, a function-scoped autouse
    fixture that has not run yet the first time this fixture builds) directly here rather
    than relying on the root autouse fixture. Without this, a cold `make test-integration`
    run (no warm partial-parse cache yet from an earlier compile) fails live MCP
    validation on ``tests/fixtures/stress_project/mcps/montecarlo.json``'s ``{{ env_var(...) }}``.
    """
    root = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"
    prev_mock_ctx = os.environ.get("ABT_MOCK_EXTERNAL_CONTEXT")
    prev_mc_token = os.environ.get("MONTECARLO_MCP_TOKEN")
    os.environ["ABT_MOCK_EXTERNAL_CONTEXT"] = "1"
    os.environ.setdefault("MONTECARLO_MCP_TOKEN", "dummy-montecarlo-mcp-token-for-integration-tests")
    try:
        return compile_manifest(root)
    finally:
        if prev_mock_ctx is None:
            os.environ.pop("ABT_MOCK_EXTERNAL_CONTEXT", None)
        else:
            os.environ["ABT_MOCK_EXTERNAL_CONTEXT"] = prev_mock_ctx
        if prev_mc_token is None:
            os.environ.pop("MONTECARLO_MCP_TOKEN", None)
        else:
            os.environ["MONTECARLO_MCP_TOKEN"] = prev_mc_token


@pytest.fixture
def _patch_runtime_deps(monkeypatch, type_smoke_root: Path):
    """Keep config-building tests isolated from runtime/tool side effects."""
    from abt.runtime import config_scanner

    monkeypatch.setattr(config_scanner, "get_package_root", lambda: type_smoke_root)
    monkeypatch.setattr("abt.runtime.get_package_root", lambda: type_smoke_root)
    monkeypatch.setattr("abt.runtime.agent_factory.get_package_root", lambda: type_smoke_root)
    monkeypatch.setattr("abt.runtime.base.discover_tools", lambda: {})
    monkeypatch.setattr("abt.runtime.get_model", lambda *a, **k: object())
    monkeypatch.setattr("abt.runtime.agent_factory.get_model", lambda *a, **k: object())
    monkeypatch.setattr("abt.mcps.registry.mcp_registry.aload_tools", lambda *a, **k: [])


@pytest.fixture
def build_type_smoke_config(type_smoke_root: Path, type_smoke_manifest, monkeypatch: pytest.MonkeyPatch):
    def _build(root: Path, agent_name: str):
        # Contract/tool dirs resolve from the active project root. The session-scoped manifest above is
        # compiled once, so whatever it published to ``os.environ`` is gone after the first test; bind the
        # project this config is built for instead of inheriting it.
        monkeypatch.setenv("ABT_PROJECT_ROOT", str(root))
        manifest = type_smoke_manifest if root.resolve() == type_smoke_root.resolve() else compile_manifest(root)
        factories = scan_agent_configs_from_manifest(manifest, project_root=root)
        rr = root / "target" / "run_results"
        return asyncio.run(factories[agent_name](rr))

    return _build


def stub_manifest(agent_names: list[str] | None = None) -> WritableManifest:
    agents = {}
    parent_map: dict[str, list[str]] = {}
    child_map: dict[str, list[str]] = {}
    for name in agent_names or []:
        agents[name] = AgentResource(
            unique_id=f"agent.test.{name}",
            name=name,
            description="d",
            source_path=f"agents/{name}.md",
            system_prompt=f"You are {name}.",
        )
        parent_map[name] = []
        child_map[name] = []
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents=agents,
        parent_map=parent_map,
        child_map=child_map,
        skills=[],
        mcps=[],
        contexts=[],
        test_suites=[],
    )
