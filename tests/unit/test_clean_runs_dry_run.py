"""``abt clean --runs`` must report a dry run as what it would remove, not as a removal."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.cli import _cli


def _project_with_one_run(root: Path) -> Path:
    (root / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    run_dir = root / "target" / "run_results" / "r1"
    run_dir.mkdir(parents=True)
    return run_dir


def test_clean_runs_dry_run_says_would_remove_and_keeps_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    run_dir = _project_with_one_run(tmp_path)

    result = CliRunner().invoke(_cli, ["clean", "--runs", "--keep", "0", "--dry-run", "--project-root", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "(dry-run) Would remove 1 run(s), keep 0" in result.output
    assert "Removed" not in result.output
    assert run_dir.is_dir()


def test_clean_runs_reports_removed_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    run_dir = _project_with_one_run(tmp_path)

    result = CliRunner().invoke(_cli, ["clean", "--runs", "--keep", "0", "--project-root", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Removed 1 run(s), kept 0" in result.output
    assert not run_dir.exists()
