"""CLI tests for ``abt test`` (runner shim + outcome rendering)."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner
from conftest import stub_manifest as _stub_manifest

from abt.cli import _cli, main
from abt.cli._run_common import render_test_outcome
from abt.runner.core import AbtRunnerResult
from abt.testing.models import TestCaseResult

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _fake_invoke_capture(captured: list[tuple[str, dict]], *, result: object = None):
    """Fake ``abt.cli.test.invoke_runner_for_cli`` recording forwarded kwargs."""

    def _fake(command: str, *, project_root: str, manifest=None, **kwargs):
        captured.append((command, {"project_root": project_root, **kwargs}))
        return AbtRunnerResult(success=True, result=result if result is not None else [])

    return _fake


def test_render_test_outcome_no_results_returns_0() -> None:
    with patch("abt.testing.reporter.print_report") as pr:
        assert render_test_outcome([], final_response=False) == 0
    pr.assert_not_called()


def test_render_test_outcome_all_pass() -> None:
    results = [
        TestCaseResult(agent="a", test_name="t", passed=True, assertions=[], run_error=""),
    ]
    with patch("abt.testing.reporter.print_report") as pr:
        assert render_test_outcome(results, final_response=False) == 0
    pr.assert_called_once_with(results)


def test_render_test_outcome_final_response_suppresses_report() -> None:
    results = [
        TestCaseResult(agent="a", test_name="t", passed=True, assertions=[], run_error=""),
    ]
    with patch("abt.testing.reporter.print_report") as report_mock:
        assert render_test_outcome(results, final_response=True) == 0
    report_mock.assert_not_called()


def test_main_test_invokes_runner_with_selector(tmp_path: Path) -> None:
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-s", "my_agent", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    command, kwargs = captured[0]
    assert command == "test"
    assert kwargs["project_root"] == str(tmp_path)
    assert kwargs["select"] == "my_agent"


def test_main_test_passes_final_response_flag_after_command(tmp_path: Path) -> None:
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-s", "my_agent", "--final-response", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    assert captured[0][1]["final_response"] is True


def test_main_test_accepts_debug_after_command(tmp_path: Path) -> None:
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-s", "my_agent", "--debug", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    assert captured[0][1]["select"] == "my_agent"


def test_main_test_without_selector_runs_all_repo_tests(tmp_path: Path) -> None:
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    # No selector and no --only-agent: the runner receives no narrowing and runs all repo tests.
    assert captured[0][1]["select"] is None
    assert captured[0][1]["only_agent"] is None


def test_main_test_forwards_upstream_closure_selector(tmp_path: Path) -> None:
    """``-s +leaf`` is forwarded verbatim; closure expansion now lives in the runner."""
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-s", "+leaf", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    assert captured[0][1]["select"] == "+leaf"


def _passing_case() -> TestCaseResult:
    return TestCaseResult(agent="a", test_name="t", passed=True, assertions=[], run_error="")


def test_main_test_passes_test_name_to_runner(tmp_path: Path) -> None:
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-n", "only_case", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured, result=[_passing_case()])):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    assert captured[0][1]["test_name"] == "only_case"


def test_main_test_name_matching_nothing_exits_nonzero(tmp_path: Path) -> None:
    """A typo'd ``-n`` must fail so a CI gate cannot pass without running a single test."""
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-n", "typo_case", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 2


def test_main_test_select_matching_no_tests_still_exits_zero(tmp_path: Path) -> None:
    captured: list[tuple[str, dict]] = []
    argv = ["abt", "test", "-s", "untested_agent", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with patch("abt.cli.test.invoke_runner_for_cli", _fake_invoke_capture(captured)):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0


def test_main_test_rejects_workflow_with_test_name(tmp_path: Path) -> None:
    """Test command rejects --workflow (-w) and --name (-n) together (mutually exclusive)."""
    argv = ["abt", "test", "-w", "my_workflow", "-n", "x", "--project-root", str(tmp_path)]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 2  # usage error (mutually exclusive options)


def test_cli_test_forwards_test_name_to_test_project(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    m = _stub_manifest(["x"])

    @contextmanager
    def _fake_bootstrap(**_kwargs: object):
        yield SimpleNamespace(
            manifest=m,
            root=tmp_path,
            merged_template_vars={},
            project_ctx=SimpleNamespace(
                providers_dir=None,
                run_results_dir=tmp_path / "rr",
                workspace=tmp_path / "ws",
            ),
        )

    runner = CliRunner()
    with (
        patch("abt.runner.stateless_prep.bootstrap_project", _fake_bootstrap),
        patch("abt.runner.core._runner_file_log_capture", lambda *a, **k: nullcontext()),
        patch("abt.runner.core.test_project", new_callable=AsyncMock, return_value=[_passing_case()]) as tp,
    ):
        result = runner.invoke(
            _cli,
            ["test", "-s", "x", "-n", "named", "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )
    assert result.exit_code == 0, result.output
    tp.assert_awaited_once()
    assert tp.await_args.kwargs["test_name"] == "named"
    assert tp.await_args.kwargs["agent_names"] == ["x"]
