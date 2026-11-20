"""CLI tests for ``abt run --auto``."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.cli import _cli
from abt.commands.routing import RoutingDecision, RoutingStrategy
from abt.runner.core import AbtRunnerResult

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _ar(name: str, description: str = "desc") -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description=description,
        source_path=f"agents/{name}.md",
        system_prompt="sys",
    )


def _manifest_agents(*agents: AgentResource) -> WritableManifest:
    names = [a.name for a in agents]
    pm = {n: [] for n in names}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={a.name: a for a in agents},
        parent_map=pm,
        child_map=pm,
        skills=[],
        mcps=[],
    )


def _run_result() -> SimpleNamespace:
    return SimpleNamespace(ok=True, error=None, text="done", footnote=None, workspace_run_id=None)


def _fake_invoke(compile_manifest: WritableManifest, exec_result: object, calls: list[tuple[str, dict]]):
    """Fake ``invoke_runner_for_cli``: the --auto flow first compiles, then executes."""

    def _fake(command: str, *, project_root: str, manifest=None, **kwargs):
        calls.append((command, kwargs))
        if command == "compile":
            return AbtRunnerResult(success=True, result=compile_manifest)
        return AbtRunnerResult(success=True, result=exec_result)

    return _fake


def test_run_without_select_is_a_usage_error(tmp_path: Path) -> None:
    import pytest

    from abt.exceptions import AbtError

    with (
        patch("abt.cli.run.prepare_cli_logging"),
        patch("abt.cli.run.setup_cli_reporter"),
        pytest.raises(AbtError, match="Missing -s/--select AGENT"),
    ):
        CliRunner().invoke(_cli, ["run", "--project-root", str(tmp_path)], catch_exceptions=False)


def test_run_auto_conflicts_with_agent_exit_2() -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        ["run", "--auto", "task", "-s", "a1", "--project-root", "."],
    )
    assert result.exit_code == 1


def test_run_auto_conflicts_with_dry_run_exit_2() -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        ["run", "--auto", "task", "--dry-run", "--project-root", "."],
    )
    assert result.exit_code == 1
    msg = (result.output + str(result.exception or "")).lower()
    assert "dry-run" in msg or "llm" in msg


def test_run_auto_empty_string_exit_2() -> None:
    runner = CliRunner()
    result = runner.invoke(_cli, ["run", "--auto", "", "--project-root", "."])
    assert result.exit_code == 1


def test_run_auto_yes_invokes_runner() -> None:
    m = _manifest_agents(_ar("a1"))
    decision = RoutingDecision(RoutingStrategy.AGENT_DELEGATED, "a1", "because")
    calls: list[tuple[str, dict]] = []
    fake = _fake_invoke(m, _run_result(), calls)
    runner = CliRunner()
    with patch("abt.cli._shim.invoke_runner_for_cli", fake):
        with patch("abt.cli.run.invoke_runner_for_cli", fake):
            with patch("abt.runtime_context.activate_project"):
                with patch("abt.commands.routing.route_query", new_callable=AsyncMock, return_value=decision):
                    result = runner.invoke(
                        _cli,
                        ["run", "--auto", "hello task", "-y", "--project-root", "."],
                    )
    assert result.exit_code == 0, result.output
    assert "Routing" in result.output
    assert "Target" in result.output
    assert "a1" in result.output
    assert "[Agent]" in result.output
    assert "Strategy" not in result.output
    assert calls[0][0] == "compile"
    assert calls[-1][0] == "run"
    #: the CLI forwards the routed selector as a bare
    # name — no `+`/`N+` sigils, no `only` kwarg, on `abt run`.
    assert calls[-1][1]["select"] == "a1"
    assert "only" not in calls[-1][1]


def test_run_auto_isolated_shows_bare_target_and_agent_badge() -> None:
    decision = RoutingDecision(RoutingStrategy.AGENT_ISOLATED, "leaf-only", "leaf")
    calls: list[tuple[str, dict]] = []
    fake = _fake_invoke(_manifest_agents(_ar("leaf-only")), _run_result(), calls)
    runner = CliRunner()
    with patch("abt.cli._shim.invoke_runner_for_cli", fake):
        with patch("abt.cli.run.invoke_runner_for_cli", fake):
            with patch("abt.runtime_context.activate_project"):
                with patch("abt.commands.routing.route_query", new_callable=AsyncMock, return_value=decision):
                    result = runner.invoke(
                        _cli,
                        ["run", "--auto", "task", "-y", "--project-root", "."],
                    )
    assert result.exit_code == 0, result.output
    assert "Target" in result.output
    assert "leaf-only" in result.output
    assert "+leaf-only" not in result.output
    assert "[Agent]" in result.output
    assert calls[-1][1]["select"] == "leaf-only"


def test_run_auto_passes_literal_user_message_for_agent() -> None:
    stem = "collision-stem"
    m = _manifest_agents(_ar("a1"))
    decision = RoutingDecision(RoutingStrategy.AGENT_ISOLATED, "a1", "pick")
    calls: list[tuple[str, dict]] = []
    fake = _fake_invoke(m, _run_result(), calls)
    runner = CliRunner()
    with patch("abt.cli._shim.invoke_runner_for_cli", fake):
        with patch("abt.cli.run.invoke_runner_for_cli", fake):
            with patch("abt.runtime_context.activate_project"):
                with patch("abt.commands.routing.route_query", new_callable=AsyncMock, return_value=decision):
                    result = runner.invoke(
                        _cli,
                        ["run", "--auto", stem, "-y", "--project-root", "."],
                    )
    assert result.exit_code == 0, result.output
    command, kwargs = calls[-1]
    assert command == "run"
    assert kwargs["prompt"] == stem
    assert kwargs["prompt_as_literal"] is True
