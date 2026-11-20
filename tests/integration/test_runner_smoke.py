"""Integration smoke tests for :class:`abt.runner.AbtRunner` against ``examples/hello-world``."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from abt.runner import AbtRunner


@pytest.fixture
def hello_world_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of ``examples/hello-world`` with its profile template activated."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    root = tmp_path / "hello-world"
    shutil.copytree(
        Path(__file__).resolve().parents[2] / "examples" / "hello-world",
        root,
        ignore=shutil.ignore_patterns("target", "logs", "profiles.yaml"),
    )
    shutil.copy(root / "profiles.yaml.example", root / "profiles.yaml")
    return root


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@pytest.mark.integration
def test_runner_compile_hello_world(hello_world_root: Path) -> None:
    """Sync :meth:`~abt.runner.AbtRunner.invoke` runs compile (uses ``asyncio.run`` internally)."""
    root = hello_world_root
    runner = AbtRunner(project_root=str(root))
    res = runner.invoke(["compile"])
    assert res.success is True
    assert res.result is not None
    assert "hello" in res.result.agents


@pytest.mark.integration
def test_runner_list_hello_world(hello_world_root: Path) -> None:
    root = hello_world_root
    runner = AbtRunner(project_root=str(root))
    res = runner.invoke(["list"])
    assert res.success is True
    assert isinstance(res.result, list)
    assert "hello" in res.result


@pytest.mark.integration
def test_runner_run_hello_mocked_llm(hello_world_root: Path) -> None:
    root = hello_world_root
    from abt.core.orchestrator import RunResult

    fake = RunResult(ok=True, text="mocked reply")
    with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake):
        runner = AbtRunner(project_root=str(root))
        res = runner.invoke(["run", "-s", "hello", "-p", "say hi"])
    assert res.success is True
    assert res.result is not None
    assert res.result.text == "mocked reply"


@pytest.mark.integration
def test_runner_compile_then_run_reuses_manifest_no_second_compile(hello_world_root: Path) -> None:
    root = hello_world_root
    runner = AbtRunner(project_root=str(root))
    c1 = runner.invoke(["compile"])
    assert c1.success is True
    manifest = c1.result

    from abt.core.orchestrator import RunResult

    fake = RunResult(ok=True, text="ok")
    with patch("abt.artifacts.compile_manifest") as mock_compile:
        with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake):
            runner2 = AbtRunner(project_root=str(root), manifest=manifest)
            res = runner2.invoke(["run", "-s", "hello", "-p", "say hi"])
    assert res.success is True
    mock_compile.assert_not_called()


@pytest.mark.integration
def test_runner_test_hello_world_mocked_judge(hello_world_root: Path) -> None:
    root = hello_world_root
    from abt.testing.models import AssertionResult, TestCaseResult

    fake_results = [
        TestCaseResult(
            agent="hello",
            test_name="smoke",
            passed=True,
            assertions=[AssertionResult(type="says", passed=True, reason="ok")],
        )
    ]
    with patch("abt.commands.test.run_all_suites", new_callable=AsyncMock, return_value=fake_results):
        runner = AbtRunner(project_root=str(root))
        res = runner.invoke(["test", "-s", "hello"])
    assert res.success is True
    assert res.result == fake_results


@pytest.mark.integration
def test_runner_compile_type_smoke_selective(type_smoke_root: Path) -> None:
    """Narrowed compile on ``tests/fixtures/stress_project``."""
    runner = AbtRunner(project_root=str(type_smoke_root))
    res = runner.invoke(["compile", "-s", "model-leaf"])
    assert res.success, res.exception
    assert res.result is not None
    assert "model-leaf" in res.result.agents


@pytest.mark.integration
def test_runner_compile_type_smoke_inline_profile_dict(type_smoke_root: Path) -> None:
    """``AbtRunner(profile=...)`` skips ``profiles.yaml``; compile still succeeds."""
    inline = {
        "type": "openai",
        "model_id": "gpt-4o-mini",
        "temperature": 0.1,
        "max_tokens": 4_000,
    }
    runner = AbtRunner(project_root=str(type_smoke_root), profile=inline)
    res = runner.invoke(["compile", "-s", "model-leaf"])
    assert res.success, res.exception
    assert res.result is not None
    assert "model-leaf" in res.result.agents


@pytest.mark.integration
def test_type_smoke_sdk_smoke_script_subprocess() -> None:
    """End-to-end ``sdk_smoke.py`` (compile, list, run/test/build mocks, manifest cache)."""
    repo = _repo_root()
    script = repo / "tests" / "fixtures" / "stress_project" / "sdk_smoke.py"
    env = {
        **os.environ,
        "PYTHONPATH": str(repo / "src"),
        "ABT_MOCK_EXTERNAL_CONTEXT": "1",
        "MONTECARLO_MCP_TOKEN": os.environ.get("MONTECARLO_MCP_TOKEN", "smoke-test-placeholder"),
    }
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}"


@pytest.mark.integration
def test_type_smoke_heavy_smoke_script_subprocess() -> None:
    """``heavy_smoke.py`` — hermetic subprocess smoke (mocked run/stream); live CLI uses same fixture + profiles.yaml."""
    repo = _repo_root()
    script = repo / "tests" / "fixtures" / "stress_project" / "heavy_smoke.py"
    env = {
        **os.environ,
        "PYTHONPATH": str(repo / "src"),
        "ABT_MOCK_EXTERNAL_CONTEXT": "1",
        "MONTECARLO_MCP_TOKEN": os.environ.get("MONTECARLO_MCP_TOKEN", "smoke-test-placeholder"),
    }
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}"
