"""Real CLI and subprocess checks against ``tests/fixtures/stress_project``.

Uses an absolute ``--project-root`` so commands work from any cwd. Optional live Bedrock
routing is gated by :envvar:`ABT_TYPE_SMOKE_LIVE`.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.commands.routing import RoutingDecision, RoutingStrategy, route_query
from abt.runner.core import AbtRunnerResult
from abt.runtime_context import activate_project, reset_runtime


@pytest.mark.integration
def test_subprocess_abt_discover_dry_run_type_smoke(abt_repo_root: Path, type_smoke_root: Path) -> None:
    proc = subprocess.run(
        [
            "uv",
            "run",
            "abt",
            "discover",
            "smoke catalog",
            "--dry-run",
            "--project-root",
            str(type_smoke_root),
        ],
        cwd=abt_repo_root,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "Agents" in out
    assert "e2e-slack-investigator" in out
    assert "smoke-seq" in out or "model-leaf" in out


@pytest.mark.integration
def test_subprocess_abt_discover_json_dry_run_type_smoke(abt_repo_root: Path, type_smoke_root: Path) -> None:
    proc = subprocess.run(
        [
            "uv",
            "run",
            "abt",
            "discover",
            "x",
            "--dry-run",
            "--json",
            "--project-root",
            str(type_smoke_root),
        ],
        cwd=abt_repo_root,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    out = proc.stdout.strip()
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out)
    assert "agents" in data
    assert any(a.get("name") == "model-leaf" for a in data["agents"])
    assert any(a.get("name") == "e2e-slack-investigator" for a in data["agents"])


@pytest.mark.integration
def test_subprocess_abt_compile_type_smoke(abt_repo_root: Path, type_smoke_root: Path) -> None:
    import os

    proc = subprocess.run(
        ["uv", "run", "abt", "compile", "--project-root", str(type_smoke_root)],
        cwd=abt_repo_root,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env={**os.environ, "ABT_MOCK_EXTERNAL_CONTEXT": "1", "NO_COLOR": "1"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "agent" in proc.stdout.lower()


def _fake_run_result() -> SimpleNamespace:
    """RunResult-ish object accepted by ``emit_cli_agent_run_outcome`` (exit 0)."""
    return SimpleNamespace(ok=True, error=None, text="", footnote=None, workspace_run_id=None)


@pytest.mark.integration
def test_cli_run_auto_type_smoke_bootstrap_and_route(type_smoke_root: Path) -> None:
    """Full compile + routing preview; execution mocked (no second LLM run).

    ``route_auto_query_for_cli`` compiles through the shim's own
    ``invoke_runner_for_cli`` (real compile); patching the ``abt.cli.run``
    binding mocks only the execution step. ``route_query`` is imported lazily
    from ``abt.commands.routing``, so the module-attr patch takes effect.
    """
    decision = RoutingDecision(RoutingStrategy.AGENT_ISOLATED, "model-leaf", "smoke pick")
    runner = CliRunner()
    with patch("abt.commands.routing.route_query", new_callable=AsyncMock, return_value=decision):
        with patch(
            "abt.cli.run.invoke_runner_for_cli",
            return_value=AbtRunnerResult(success=True, result=_fake_run_result()),
        ):
            result = runner.invoke(
                _cli,
                [
                    "run",
                    "--auto",
                    "tell me about brazil",
                    "-y",
                    "--project-root",
                    str(type_smoke_root),
                ],
            )
    assert result.exit_code == 0, result.output
    assert "model-leaf" in result.output
    assert "Routing" in result.output
    assert "[Agent]" in result.output
    assert "Target" in result.output
    assert "Strategy" not in result.output


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("ABT_TYPE_SMOKE_LIVE") != "1",
    reason="Set ABT_TYPE_SMOKE_LIVE=1 to run one real Bedrock routing call (uses credentials in type_smoke profiles.yaml).",
)
@pytest.mark.asyncio
async def test_live_route_query_type_smoke(type_smoke_root: Path, type_smoke_manifest) -> None:
    """Optional: real ``route_query`` against compiled manifest (costs a small model call)."""
    try:
        activate_project(type_smoke_root, publish_profile_env=True)
        manifest = type_smoke_manifest
        decision = await route_query(
            "Run the alert investigation workflow with Slack",
            manifest,
        )
        assert decision.name in manifest.agents
    finally:
        reset_runtime()


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("ABT_TYPE_SMOKE_LIVE") != "1",
    reason="Set ABT_TYPE_SMOKE_LIVE=1 for optional live discover (costs a model call).",
)
@pytest.mark.asyncio
async def test_live_discover_unified_type_smoke(type_smoke_root: Path, type_smoke_manifest) -> None:
    from abt.commands.discover import discover_unified

    try:
        activate_project(type_smoke_root, publish_profile_env=True)
        manifest = type_smoke_manifest
        matches = await discover_unified("prompt template for sequential smoke", manifest, top_k=5)
        kinds = {m.kind.value for m in matches}
        assert kinds == {"agents"}
    finally:
        reset_runtime()
