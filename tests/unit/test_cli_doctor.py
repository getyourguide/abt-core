"""CLI tests for ``abt doctor`` output flags."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.doctor.models import DoctorFinding, DoctorReport
from abt.exceptions import AbtError

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


@contextmanager
def _fake_bootstrap(**_kwargs: object):
    yield SimpleNamespace(manifest=MagicMock(), root=Path("."), project_ctx=SimpleNamespace(mcps_dir=None))


@pytest.mark.parametrize("flags", [[], ["-fr"]])
def test_doctor_prints_report_with_and_without_final_response(flags: list[str], tmp_path: Path) -> None:
    """``-fr`` only quiets progress; the report is doctor's output and must still be rendered."""
    report = DoctorReport(findings=(), agents_checked=1)
    with (
        patch("abt.cli.doctor.bootstrap_project", _fake_bootstrap),
        patch("abt.cli.doctor.doctor_project", new_callable=AsyncMock, return_value=report),
        patch("abt.cli.doctor.render_doctor_text", return_value="rendered") as render,
    ):
        result = CliRunner().invoke(_cli, ["doctor", *flags, "--project-root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    render.assert_called_once_with(report, color=False, show_suppressed=False)


def test_doctor_deep_without_profile_fails_with_cli_message(tmp_path: Path) -> None:
    """--deep needs a model profile; the error must name the CLI fix, not the SDK's activate_project()."""
    doctor = AsyncMock()
    with (
        patch("abt.cli.doctor.bootstrap_project", _fake_bootstrap),
        patch("abt.cli.doctor.doctor_project", doctor),
        patch("abt.cli.doctor.active_profile_or_none", return_value=None),
    ):
        result = CliRunner().invoke(_cli, ["doctor", "--deep", "--project-root", str(tmp_path)])
    err = result.exception
    assert isinstance(err, AbtError)
    assert (err.code, err.exit_code) == ("E_NO_PROFILE", 1)
    assert "--deep needs a model profile" in err.message
    assert "activate_project" not in err.message
    doctor.assert_not_awaited()


@pytest.mark.parametrize(
    ("flags", "severity", "exit_code"),
    [
        ([], "error", 0),
        (["--fail-on", "warning"], "info", 0),
        (["--fail-on", "warning"], "warning", 1),
        (["--fail-on", "error"], "warning", 0),
        (["--fail-on", "error"], "error", 1),
    ],
)
def test_doctor_fail_on_sets_exit_code_from_severity(
    flags: list[str], severity: str, exit_code: int, tmp_path: Path
) -> None:
    finding = DoctorFinding(agent="a", rule="r", severity=severity, message="m")
    report = DoctorReport(findings=(finding,), agents_checked=1)
    with (
        patch("abt.cli.doctor.bootstrap_project", _fake_bootstrap),
        patch("abt.cli.doctor.doctor_project", new_callable=AsyncMock, return_value=report),
        patch("abt.cli.doctor.render_doctor_text", return_value="rendered") as render,
    ):
        result = CliRunner().invoke(_cli, ["doctor", *flags, "--project-root", str(tmp_path)])
    assert result.exit_code == exit_code, result.output
    render.assert_called_once_with(report, color=False, show_suppressed=False)


def test_doctor_fail_on_explains_the_exit_code_and_still_renders_the_report(tmp_path: Path) -> None:
    findings = tuple(
        DoctorFinding(agent="a", rule="r", severity=sev, message="m") for sev in ("warning", "error", "info")
    )
    report = DoctorReport(findings=findings, agents_checked=1)
    with (
        patch("abt.cli.doctor.bootstrap_project", _fake_bootstrap),
        patch("abt.cli.doctor.doctor_project", new_callable=AsyncMock, return_value=report),
        patch("abt.cli.doctor.render_doctor_text", return_value="rendered") as render,
    ):
        result = CliRunner().invoke(_cli, ["doctor", "--fail-on", "warning", "--project-root", str(tmp_path)])
    assert result.exit_code == 1
    assert "2 finding(s) at or above --fail-on warning" in result.output
    render.assert_called_once_with(report, color=False, show_suppressed=False)


def test_doctor_fail_on_rejects_unknown_severity(tmp_path: Path) -> None:
    result = CliRunner().invoke(_cli, ["doctor", "--fail-on", "info", "--project-root", str(tmp_path)])
    assert result.exit_code == 2
    assert "--fail-on" in result.output


def _invoke(args: list[str], report: DoctorReport, tmp_path: Path, *, profile: object | None = object()):
    with (
        patch("abt.cli.doctor.bootstrap_project", _fake_bootstrap),
        patch("abt.cli.doctor.doctor_project", new_callable=AsyncMock, return_value=report) as run,
        patch("abt.cli.doctor.active_profile_or_none", return_value=profile),
    ):
        result = CliRunner().invoke(_cli, ["doctor", *args, "--project-root", str(tmp_path)])
    return result, run


def _warn(agent: str = "a", rule: str = "r") -> DoctorFinding:
    return DoctorFinding(agent=agent, rule=rule, severity="warning", message="m")


def test_doctor_write_baseline_records_findings_and_exits_zero(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    report = DoctorReport(findings=(_warn("a", "r1"), _warn("b", "r2")), agents_checked=2)
    result, _ = _invoke(["--write-baseline", str(path)], report, tmp_path)
    assert result.exit_code == 0, result.output
    assert "Recorded 2 finding(s)" in result.output
    assert "ERROR" not in result.output
    assert path.is_file()


def test_doctor_baseline_gates_only_new_findings_and_says_how_many_were_known(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    _invoke(["--write-baseline", str(path)], DoctorReport(findings=(_warn("a", "r1"),), agents_checked=1), tmp_path)
    known = DoctorReport(findings=(_warn("a", "r1"),), agents_checked=1)
    assert _invoke(["--fail-on", "warning", "--baseline", str(path)], known, tmp_path)[0].exit_code == 0

    fresh = DoctorReport(findings=(_warn("a", "r1"), _warn("a", "r2")), agents_checked=1)
    result, _ = _invoke(["--fail-on", "warning", "--baseline", str(path)], fresh, tmp_path)
    assert result.exit_code == 1
    assert "1 new finding(s) at or above --fail-on warning (1 baselined)" in result.output


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--baseline", "x.json"], "--baseline only affects --fail-on"),
        (["--fail-on", "warning", "--baseline", "x.json", "--write-baseline", "y.json"], "separate steps"),
        (["--fail-on", "warning", "--baseline", "missing.json"], "not found"),
    ],
)
def test_doctor_rejects_bad_baseline_usage_before_doing_any_work(
    extra: list[str], message: str, tmp_path: Path
) -> None:
    result, run = _invoke(extra, DoctorReport(findings=(), agents_checked=1), tmp_path)
    assert isinstance(result.exception, AbtError)
    assert result.exception.code == "E_CLI_USAGE"
    assert message in result.exception.message
    run.assert_not_awaited()


def test_doctor_format_json_prints_only_json(tmp_path: Path) -> None:
    import orjson

    report = DoctorReport(findings=(_warn(),), agents_checked=1)
    result, _ = _invoke(["--format", "json"], report, tmp_path)
    assert result.exit_code == 0
    assert orjson.loads(result.output)["findings"][0]["rule"] == "r"


def test_doctor_notes_which_checks_could_not_run_without_a_profile(tmp_path: Path) -> None:
    report = DoctorReport(findings=(), agents_checked=1)
    result, _ = _invoke([], report, tmp_path, profile=None)
    assert "no model profile is active" in result.output
    assert "context_bloat" in result.output
    assert "no model profile" not in _invoke([], report, tmp_path)[0].output


def test_doctor_json_lists_skipped_rules_instead_of_printing_a_note(tmp_path: Path) -> None:
    import orjson

    result, _ = _invoke(["--format", "json"], DoctorReport(findings=(), agents_checked=1), tmp_path, profile=None)
    assert "context_bloat" in orjson.loads(result.output)["skipped_rules_no_profile"]


@pytest.mark.parametrize(
    "report",
    [
        DoctorReport(findings=(), agents_checked=0),
        DoctorReport(findings=(), agents_checked=1, unchecked_agents=("keyed",)),
    ],
    ids=["no-agents", "unchecked-agent"],
)
def test_doctor_exits_one_when_the_project_could_not_be_fully_checked(report: DoctorReport, tmp_path: Path) -> None:
    """A gate that checked nothing, or could not check an agent, must not pass; --fail-on is irrelevant."""
    result, _ = _invoke([], report, tmp_path)
    assert result.exit_code == 1
    expected = "could not check some agents" if report.unchecked_agents else "no agents to check"
    assert expected in result.output


def test_doctor_does_not_record_a_baseline_for_an_incomplete_run(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    report = DoctorReport(findings=(), agents_checked=0)
    result, _ = _invoke(["--write-baseline", str(path)], report, tmp_path)
    assert result.exit_code == 1
    assert not path.exists()


def test_doctor_show_suppressed_flag_reaches_the_renderer(tmp_path: Path) -> None:
    report = DoctorReport(findings=(), agents_checked=1, muted=(_warn("a", "ctx"),))
    result, _ = _invoke(["--show-suppressed"], report, tmp_path)
    assert result.exit_code == 0, result.output
    assert "Suppressed (1):" in result.output
    assert "Suppressed" not in _invoke([], report, tmp_path)[0].output
