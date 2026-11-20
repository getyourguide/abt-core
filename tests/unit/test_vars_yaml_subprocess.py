"""Subprocess integration: ``abt compile`` with ``vars.yaml`` support."""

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


def test_compile_succeeds_with_vars_yaml(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('from_file') }}.\n",
        encoding="utf-8",
    )
    (tmp_path / "vars.yaml").write_text(
        yaml.safe_dump({"from_file": "hello"}),
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path)
    assert proc.returncode == 0, proc.stderr


def test_abt_yaml_vars_override_vars_yaml(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('shared') }}.\n",
        encoding="utf-8",
    )
    (tmp_path / "vars.yaml").write_text(
        yaml.safe_dump({"shared": "from_vars_yaml"}),
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        yaml.safe_dump({"vars": {"shared": "from_abt_yaml"}}),
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path)
    assert proc.returncode == 0, proc.stderr


def test_cli_vars_override_vars_yaml(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('key') }}.\n",
        encoding="utf-8",
    )
    (tmp_path / "vars.yaml").write_text(
        yaml.safe_dump({"key": "file_value"}),
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path, "--vars", "{key: cli_value}")
    assert proc.returncode == 0, proc.stderr


def test_missing_var_error_mentions_vars_yaml(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nUse {{ var('missing') }}.\n",
        encoding="utf-8",
    )
    proc = _run_abt_compile(tmp_path)
    assert proc.returncode == 1
    assert "vars.yaml" in proc.stderr
