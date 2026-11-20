"""Tests for ``--dry-run`` on run and test."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.cli._render.dry_run_render import render_dry_run_plan
from abt.commands.dry_run import DryRunPlan, RunAgentDryRunSection, dry_run_plan_to_dict
from abt.runner import AbtRunner, parse_runner_cli_args

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


@pytest.fixture
def hello_world_root() -> Path:
    return Path(__file__).resolve().parents[2] / "examples" / "hello-world"


def test_render_dry_run_plan_use_c_false_no_escapes(capsys: pytest.CaptureFixture[str]) -> None:
    sec = RunAgentDryRunSection(selector_label="demo", execution_order=("demo",), resolved_prompt_chars=11)
    plan = DryRunPlan(
        command="run",
        project_root="/tmp/p",
        project_name="proj",
        schema_version="v1",
        profile_model_hint="m1",
        section=sec,
    )
    render_dry_run_plan(plan, use_c=False)
    out = capsys.readouterr().out
    assert "Dry-run plan" in out
    assert "\x1b[" not in out


def test_dry_run_plan_to_dict_roundtrip() -> None:
    sec = RunAgentDryRunSection(selector_label="x", resolved_prompt_chars=3)
    plan = DryRunPlan("run", "/r", "n", "v1", "hint", sec)
    d = dry_run_plan_to_dict(plan)
    assert d["command"] == "run"
    assert d["project_name"] == "n"
    assert d["section"]["kind"] == "run_agent"
    assert d["section"]["selector_label"] == "x"


def test_cli_run_dry_run_hello_world(hello_world_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "run",
            "--project-root",
            str(hello_world_root),
            "-s",
            "hello",
            "-p",
            "hi",
            "--dry-run",
        ],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    assert "Dry-run plan" in result.output
    assert "hello" in result.output
    assert "\x1b[" not in result.output


def test_cli_run_select_flag_aliases_positional_agent_name(hello_world_root: Path) -> None:
    """``-s/--select`` is an alias for the positional AGENT_NAME, like ``abt doctor``/``abt test``."""
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "run",
            "--project-root",
            str(hello_world_root),
            "-s",
            "hello",
            "-p",
            "hi",
            "--dry-run",
        ],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    assert "hello" in result.output


def test_cli_test_dry_run_hello_world(hello_world_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "test",
            "--project-root",
            str(hello_world_root),
            "-s",
            "hello",
            "--dry-run",
        ],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    assert "1x not_contains, 1x python, 1x says" in result.output


@pytest.mark.parametrize("cmd", ["compile", "list"])
def test_parse_runner_rejects_dry_run_on_unsupported_command(cmd: str) -> None:
    with pytest.raises(ValueError, match="dry-run"):
        parse_runner_cli_args([cmd, "--dry-run"], {})


def test_cli_run_dry_run_standalone_missing_prompt_fails(hello_world_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        ["run", "--project-root", str(hello_world_root), "--dry-run"],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code != 0


def test_cli_test_dry_run_no_matching_suites() -> None:
    """Agent exists in manifest but has no YAML suite → empty dry-run test section."""
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "test",
            "--project-root",
            str(Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"),
            "-s",
            "chat",
            "--dry-run",
        ],
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert result.exit_code == 0, result.output
    assert "No matching test suites" in result.output


@pytest.mark.asyncio
async def test_runner_run_dry_run_returns_dict(hello_world_root: Path) -> None:
    r = AbtRunner(project_root=str(hello_world_root))
    out = await r.ainvoke(
        ["run", "-s", "hello", "-p", "hi", "--dry-run"],
    )
    assert out.success
    assert isinstance(out.result, dict)
    assert out.result.get("command") == "run"
    assert "section" in out.result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (["test", "--select", "hello", "--dry-run"], "test"),
        (["run", "-s", "hello", "-p", "x", "--dry-run"], "run"),
    ],
)
async def test_runner_dry_run_returns_dict_for_commands(
    hello_world_root: Path,
    argv: list[str],
    command: str,
) -> None:
    r = AbtRunner(project_root=str(hello_world_root))
    out = await r.ainvoke(argv)
    assert out.success, out.exception
    assert isinstance(out.result, dict)
    assert out.result.get("command") == command
