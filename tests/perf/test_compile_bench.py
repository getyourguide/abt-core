"""Compile benchmarks: cold vs warm (partial-parse cache) compile of ``tests/fixtures/stress_project``.

Run with: ``uv run pytest tests/perf/test_compile_bench.py -m perf``
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from abt.artifacts.compile import compile_manifest

_FIXTURE_PROJECT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"

# Warm (cache hit) compile budget, deliberately generous so shared CI runners do not flake.
_WARM_COMPILE_BUDGET_S = 0.25


@pytest.fixture
def project_copy(tmp_path: Path) -> Path:
    # Compile writes ``target/`` and the partial-parse cache next to the project; work on a copy.
    root = tmp_path / "stress_project"
    shutil.copytree(_FIXTURE_PROJECT, root, ignore=shutil.ignore_patterns("target", "logs", "__pycache__"))
    return root


@pytest.mark.perf
def test_cold_compile(benchmark, project_copy: Path):
    """Full compile with the partial-parse cache disabled."""
    manifest = benchmark(compile_manifest, project_copy, use_partial_parse=False)
    assert manifest.agents


@pytest.mark.perf
def test_warm_compile(benchmark, project_copy: Path, monkeypatch: pytest.MonkeyPatch):
    """Compile served from the partial-parse cache."""
    # ``ABT_PARTIAL_PARSE=0`` in the caller's environment would turn every "warm" run into a full compile.
    monkeypatch.setenv("ABT_PARTIAL_PARSE", "1")
    compile_manifest(project_copy)  # populate the cache
    manifest = benchmark(compile_manifest, project_copy)
    assert manifest.agents
    mean = benchmark.stats.stats.mean
    assert mean < _WARM_COMPILE_BUDGET_S, (
        f"warm compile mean={mean * 1e3:.1f}ms over budget {_WARM_COMPILE_BUDGET_S * 1e3:.0f}ms"
    )
