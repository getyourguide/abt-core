"""Sequential isolation (-s agent, no +) with context.* + max_chars."""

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
    """Stub external context fetches for compile (Confluence/S3)."""
    import abt.context.resolver as resolver_mod

    real = resolver_mod.resolve_context_content

    def _wrap(ref: ContextRef, project_root: Path, **kwargs: object) -> str:
        if ref.provider == "s3":
            return '{"mock": "s3-stub-for-sequential-test"}\n'
        if ref.provider == "confluence":
            return "# mock confluence\n"
        return real(ref, project_root, **kwargs)

    monkeypatch.setattr(resolver_mod, "resolve_context_content", _wrap)


def test_sequential_agent_config_renders_both_contexts_without_file_paths() -> None:
    """Mirrors `abt run -s context_path_sequential` : inline only."""
    manifest = compile_manifest(EXAMPLE_ROOT)
    assert "context_path_sequential" in manifest.agents

    try:
        tool = AgentBuildTool(project_root=EXAMPLE_ROOT, manifest=manifest)
    except (FileNotFoundError, ValueError) as exc:
        pytest.skip(f"stress_project profile/MCP: {exc}")

    rr = EXAMPLE_ROOT / "target" / "run_results"

    async def _get() -> object:
        return await tool.get_config("context_path_sequential", run_results_dir=rr)

    cfg = asyncio.run(_get())

    sp = cfg.system_prompt
    assert "--- context: example_path_check_seq ---" in sp
    assert "--- context: airflow_vars_seq ---" in sp
    assert "content_path:" not in sp
    # Short bodies may fit entirely under max_chars=400 (no truncation note).
    assert "Sequential smoke" in sp
    assert "mock" in sp.lower()


def test_sequential_agent_does_not_materialize_context_subdirs(tmp_path: Path) -> None:
    """Sequential render must not write under run_results/context/{local,s3}/."""
    manifest = compile_manifest(EXAMPLE_ROOT)
    try:
        tool = AgentBuildTool(project_root=EXAMPLE_ROOT, manifest=manifest)
    except (FileNotFoundError, ValueError) as exc:
        pytest.skip(f"stress_project profile/MCP: {exc}")

    isolated_rr = tmp_path / "run_results"
    isolated_rr.mkdir(parents=True)

    async def _get() -> None:
        await tool.get_config("context_path_sequential", run_results_dir=isolated_rr)

    asyncio.run(_get())

    ctx_root = isolated_rr / "context"
    assert not ctx_root.exists() or not any(ctx_root.rglob("*.md"))
