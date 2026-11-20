"""``abt lint`` outside a project is an error, like every other command."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from abt.cli import _cli
from abt.exceptions import AbtError


def test_lint_without_a_project_fails_with_e_no_project(tmp_path: Path) -> None:
    result = CliRunner().invoke(_cli, ["lint", "--project-root", str(tmp_path)])
    assert isinstance(result.exception, AbtError)
    assert result.exception.code == "E_NO_PROJECT"
    assert "properly formatted" not in result.output


def test_lint_inside_a_project_still_succeeds(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("name: p\n", encoding="utf-8")
    result = CliRunner().invoke(_cli, ["lint", "--project-root", str(tmp_path)])
    assert result.exit_code == 0
    assert "properly formatted" in result.output
