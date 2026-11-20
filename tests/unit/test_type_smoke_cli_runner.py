"""CLI smoke against ``tests/fixtures/stress_project`` — no real LLM calls.

Execution-style ``run`` / ``build`` / ``test`` paths use AsyncMocks at the command boundary.
``discover --dry-run --json`` stays dry-run-only (live discover would route/embed).

For real Bedrock/API calls with ``tests/fixtures/stress_project/profiles.yaml``, see
``tests/integration/test_type_smoke_cli_live.py`` (``ABT_TYPE_SMOKE_CLI_LIVE=1``).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.runner.core import AbtRunnerResult

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_TYPE_SMOKE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"


@pytest.fixture
def profiles_dir(tmp_path: Path) -> Path:
    """``profiles.yaml`` is gitignored; build it from the tracked example so a fresh clone is self-sufficient."""
    shutil.copy(_TYPE_SMOKE / "profiles.yaml.example", tmp_path / "profiles.yaml")
    return tmp_path


@pytest.fixture(autouse=True)
def _no_agent_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_cli_compile_type_smoke_exits_zero() -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        ["compile", "--project-root", str(_TYPE_SMOKE)],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    assert "Compiled" in result.output


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_cli_run_e2e_slack_investigator_mocked(profiles_dir: Path) -> None:
    """``e2e-slack-investigator``'s own ``prompts:`` entry (``e2e_slack_roundtrip``) contains a
    ``{{ source('slack_thread') }}`` ref that only resolves when the agent is reached through
    its workflow (``workflows/e2e_slack_investigator.yaml``) — a bare ``abt run`` with no ``-p``
    would hit the own-turn fallback and now correctly raise ``E_PROMPT_UNRESOLVED_WORKFLOW_REF``
    instead of leaking literal Jinja to the model. This test exercises the CLI wiring for a bare
    ``abt run`` with an explicit literal ``-p``/``--prompt``, mocking the agent-execution choke
    point it actually calls (``run_project_invocation``, not ``run_manifest_workflow`` — that's
    dispatch-only)."""
    wf_out = MagicMock(ok=True, text="", error=None, footnote=None)
    runner = CliRunner()
    with patch(
        "abt.runner.core.run_project_invocation",
        new_callable=AsyncMock,
        return_value=wf_out,
    ) as mock_run:
        result = runner.invoke(
            _cli,
            [
                "run",
                "-s",
                "e2e-slack-investigator",
                "-p",
                "Summarize this thread.",
                "--project-root",
                str(_TYPE_SMOKE),
                "--profiles-dir",
                str(profiles_dir),
            ],
            env={**os.environ, "NO_COLOR": "1"},
        )
    assert result.exit_code == 0, result.output
    assert mock_run.await_count == 1


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_cli_list_workflow_e2e_slack_investigator(profiles_dir: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "list",
            "--project-root",
            str(_TYPE_SMOKE),
            "--profiles-dir",
            str(profiles_dir),
            "--agent",
            "e2e-slack-investigator",
        ],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    assert "e2e-slack-investigator" in result.output


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_cli_discover_dry_run_json_shape(profiles_dir: Path) -> None:
    import json

    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "discover",
            "sequential agent smoke",
            "--project-root",
            str(_TYPE_SMOKE),
            "--profiles-dir",
            str(profiles_dir),
            "--dry-run",
            "--json",
        ],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    # CliRunner merges stderr (logging) into output; find the JSON object by locating its boundaries.
    raw = result.output
    start = raw.index("{")
    data = json.loads(raw[start:])
    assert "agents" in data


def _fake_run_result() -> SimpleNamespace:
    """RunResult-ish object accepted by ``emit_cli_agent_run_outcome`` (exit 0)."""
    return SimpleNamespace(ok=True, error=None, text="", footnote=None, workspace_run_id=None)


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_cli_run_agent_with_text_mocked(profiles_dir: Path) -> None:
    """``abt run -s AGENT -p TEXT`` forwards parsed flags to the runner shim."""
    runner = CliRunner()
    with patch(
        "abt.cli.run.invoke_runner_for_cli",
        return_value=AbtRunnerResult(success=True, result=_fake_run_result()),
    ) as mock_run:
        result = runner.invoke(
            _cli,
            [
                "run",
                "-s",
                "model-leaf",
                "-p",
                "hi",
                "--project-root",
                str(_TYPE_SMOKE),
                "--profiles-dir",
                str(profiles_dir),
                "--no-show-llm-output",
            ],
            env={**os.environ, "NO_COLOR": "1"},
        )
    assert result.exit_code == 0, result.output
    assert mock_run.call_count == 1
    assert mock_run.call_args.args[0] == "run"
    call_kw = mock_run.call_args.kwargs
    assert call_kw.get("select") == "model-leaf"
    assert call_kw.get("prompt") == "hi"
    assert call_kw.get("show_llm_output") is False


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
def test_cli_test_select_agent_mocked(profiles_dir: Path) -> None:
    runner = CliRunner()
    with patch(
        "abt.cli.test.invoke_runner_for_cli",
        return_value=AbtRunnerResult(success=True, result=[]),
    ) as mock_t:
        result = runner.invoke(
            _cli,
            [
                "test",
                "-s",
                "model-leaf",
                "--project-root",
                str(_TYPE_SMOKE),
                "--profiles-dir",
                str(profiles_dir),
            ],
            env={**os.environ, "NO_COLOR": "1"},
        )
    assert result.exit_code == 0, result.output
    assert mock_t.call_count == 1
    assert mock_t.call_args.args[0] == "test"
    assert mock_t.call_args.kwargs.get("select") == "model-leaf"
