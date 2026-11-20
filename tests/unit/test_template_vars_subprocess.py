"""Subprocess checks for ``abt compile`` and template vars (runs in default CI)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _run_abt_compile(tmp_path: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[2]
    argv = ["abt", "compile", "--project-root", str(tmp_path), "--no-manifest", *list(extra)]
    code = f"import sys; sys.argv = {argv!r}; from abt.cli import main; main()"
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=repo_root,
    )


def test_abt_compile_fails_when_required_var_missing(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('must_provide') }}.\n",
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path)
    assert proc.returncode == 1
    assert "must_provide" in proc.stderr


def test_abt_compile_succeeds_with_vars_cli(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('must_provide') }}.\n",
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path, "--vars", "{must_provide: ok}")
    assert proc.returncode == 0, proc.stderr


def test_abt_compile_succeeds_with_abt_yaml_vars(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('from_yaml') }}.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        yaml.safe_dump({"vars": {"from_yaml": "yes"}}),
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path)
    assert proc.returncode == 0, proc.stderr
