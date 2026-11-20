"""Tests for ``abt clean`` CLI."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from abt.cli import _cli


def test_clean_creates_fresh_artifacts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    art = tmp_path / "target"
    art.mkdir()
    stale = art / "manifest.json"
    stale.write_text("{}", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(_cli, ["clean", "--project-root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "Cleaned artifacts" in result.output
    assert (art / "manifest.json").exists() is False


def test_clean_dry_run_lists_artifacts_and_removes_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    art = tmp_path / "target"
    (art / "run_results" / "r1").mkdir(parents=True)
    (art / "manifest.json").write_text("{}", encoding="utf-8")

    result = CliRunner().invoke(_cli, ["clean", "--dry-run", "--project-root", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Cleaned artifacts" not in result.output
    assert "(dry-run) Would remove 2 item(s)" in result.output
    assert "manifest.json" in result.output
    assert "run_results" in result.output
    assert (art / "manifest.json").is_file()
    assert (art / "run_results" / "r1").is_dir()
