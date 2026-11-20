"""Integration smoke: ``abt test`` YAML loading against a real project layout."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from abt.project import ProjectContext
from abt.testing.loader import load_test_suites
from abt.testing.runner import run_test_suite


@pytest.mark.integration
def test_type_smoke_project_committed_all_assertion_types_suite(type_smoke_root: Path) -> None:
    """``tests/fixtures/stress_project/tests/smoke_assertions.yaml`` loads with every free check type plus ``says``."""
    suites = load_test_suites(type_smoke_root / "tests", agent_filter={"model-leaf"})
    assert len(suites) == 1
    assert suites[0].agent == "model-leaf"
    case = suites[0].tests[0]
    assert case.name == "all_assertion_types"
    assert [kind for kind, _ in case.checks.items()] == ["says", "contains", "matches", "json_schema", "python"]


@pytest.mark.integration
def test_load_test_suites_from_example_layout(type_smoke_root: Path, type_smoke_manifest, tmp_path: Path) -> None:
    """Compile manifest and load a minimal suite from a synthetic tests/ directory."""
    manifest = type_smoke_manifest
    assert manifest.agents

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "leaf.yaml").write_text(
        "agents:\n"
        "  - agent: model-leaf\n"
        "    tests:\n"
        "      - name: smoke\n"
        "        prompt: ping\n"
        "        says: [Acknowledges the prompt.]\n",
        encoding="utf-8",
    )

    suites = load_test_suites(tests_dir)
    assert len(suites) == 1
    assert suites[0].agent == "model-leaf"
    assert "model-leaf" in manifest.agents

    ctx = ProjectContext.from_root(type_smoke_root)
    assert ctx.tests_dir == (type_smoke_root / "tests").resolve()


@pytest.mark.integration
def test_run_test_suite_runs_the_agent_through_the_factory(tmp_path: Path) -> None:
    """``abt test`` runs a suite's agent through the factory."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "one.yaml").write_text(
        "agents:\n"
        "  - agent: model-leaf\n"
        "    tests:\n"
        "      - name: smoke\n"
        "        prompt: ping\n"
        "        says: [Acknowledges the prompt.]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(tests_dir)
    assert len(suites) == 1
    factory = MagicMock()
    factory.context.project_root = tmp_path
    factory.run_by_name = AsyncMock(
        return_value=SimpleNamespace(ok=False, error="intentional short-circuit", text=""),
    )

    async def _run() -> None:
        await run_test_suite(suites[0], factory)

    asyncio.run(_run())
    assert factory.run_by_name.await_count == 1
