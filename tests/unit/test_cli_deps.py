"""CLI tests for ``abt deps``."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from abt.cli import _cli


def test_deps_invokes_install(tmp_path: Path) -> None:
    runner = CliRunner()
    with patch("abt.cli.deps.install_declared_packages", return_value=[]) as m:
        r = runner.invoke(_cli, ["deps", "--project-root", str(tmp_path)])
    assert r.exit_code == 0
    m.assert_called_once()
    assert "Installed" in r.output


def test_deps_not_implemented_exit_2(tmp_path: Path) -> None:
    runner = CliRunner()
    with patch(
        "abt.cli.deps.install_declared_packages",
        side_effect=NotImplementedError("pypi"),
    ):
        r = runner.invoke(_cli, ["deps", "--project-root", str(tmp_path)])
    assert r.exit_code == 2


def test_deps_value_error_exit_1(tmp_path: Path) -> None:
    runner = CliRunner()
    with patch(
        "abt.cli.deps.install_declared_packages",
        side_effect=ValueError("git failed"),
    ):
        r = runner.invoke(_cli, ["deps", "--project-root", str(tmp_path)])
    assert r.exit_code == 1
    assert "git failed" in r.output


def test_deps_upgrade_flag_forwarded(tmp_path: Path) -> None:
    runner = CliRunner()
    with patch("abt.cli.deps.install_declared_packages", return_value=[]) as m:
        r = runner.invoke(_cli, ["deps", "--project-root", str(tmp_path), "--upgrade"])
    assert r.exit_code == 0
    assert m.call_args.kwargs["upgrade"] is True


def test_deps_default_upgrade_is_false(tmp_path: Path) -> None:
    runner = CliRunner()
    with patch("abt.cli.deps.install_declared_packages", return_value=[]) as m:
        runner.invoke(_cli, ["deps", "--project-root", str(tmp_path)])
    assert m.call_args.kwargs["upgrade"] is False


def test_deps_reports_lockfile_when_written(tmp_path: Path) -> None:
    def fake_install(root: Path, *, clean: bool = False, upgrade: bool = False, on_progress=None) -> list[Path]:
        (Path(root) / "abt_packages.lock.yml").write_text("source_hash: h\npackages: []\n", encoding="utf-8")
        return []

    runner = CliRunner()
    with patch("abt.cli.deps.install_declared_packages", side_effect=fake_install):
        r = runner.invoke(_cli, ["deps", "--project-root", str(tmp_path)])
    assert r.exit_code == 0
    assert "abt_packages.lock.yml" in r.output
