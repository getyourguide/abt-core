"""Deep-agent context files are materialized at compile time under target/context."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from abt import AgentBuildTool
from abt.artifacts import compile_manifest
from abt.context.resolver import ContextRef

pytestmark = pytest.mark.integration

EXAMPLE_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"


@pytest.fixture(autouse=True)
def _context_compile_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    # Other tests set AGENT_WORKSPACE_DIR; compile materializes under workspace, not project_root.
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    import abt.context.resolver as resolver_mod

    real = resolver_mod.resolve_context_content

    def _wrap(ref: ContextRef, project_root: Path, **kwargs: object) -> str:
        if ref.provider == "s3":
            return '{"mock": "s3-stub"}\n'
        if ref.provider == "confluence":
            return "# Mock Confluence page\nstub body\n"
        return real(ref, project_root, **kwargs)

    monkeypatch.setattr(resolver_mod, "resolve_context_content", _wrap)

    # ``tool.get_config(...)`` resolves the profile's model, which imports
    # ``langchain_aws`` when ``stress_project`` points at Bedrock. This test
    # only exercises context materialization, so stub the model factory the
    # same way ``_patch_runtime_deps`` does for type_smoke tests.
    monkeypatch.setattr("abt.runtime.get_model", lambda *a, **k: object(), raising=False)
    monkeypatch.setattr("abt.runtime.agent_factory.get_model", lambda *a, **k: object(), raising=False)


def test_supervisor_materializes_local_s3_confluence_subdirs(tmp_path: Path) -> None:
    root_ctx = EXAMPLE_ROOT / "target" / "context"
    if root_ctx.exists():
        import shutil

        shutil.rmtree(root_ctx)
    manifest = compile_manifest(EXAMPLE_ROOT)
    try:
        tool = AgentBuildTool(project_root=EXAMPLE_ROOT, manifest=manifest)
    except (FileNotFoundError, ValueError) as exc:
        pytest.skip(f"stress_project profile/MCP: {exc}")

    rr = tmp_path / "run_results"
    rr.mkdir(parents=True)

    async def _get() -> None:
        await tool.get_config("context_path_supervisor", run_results_dir=rr)

    asyncio.run(_get())

    assert (root_ctx / "local" / "example_path_check.md").is_file()
    assert (root_ctx / "s3" / "airflow_vars_json.md").is_file()
    assert (root_ctx / "confluence" / "incident-management-wiki.md").is_file()
