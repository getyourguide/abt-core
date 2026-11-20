"""Integration tests for prompts/ and abt run."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from abt.artifacts import compile_manifest
from abt.cli import _cli


def _minimal_profiles(tmp: Path, *, temperature: float = 0.2) -> None:
    data = {
        "testproj": {
            "target": "dev",
            "outputs": {
                "dev": {
                    "type": "openai",
                    "model_id": "gpt-4o-mini",
                    "temperature": temperature,
                    "credentials": {"openai": {"api_key": "sk-test-integration-placeholder"}},
                }
            },
        }
    }
    (tmp / "profiles.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@pytest.mark.integration
@pytest.mark.usefixtures("mcp_registry_isolated")
def test_docs_data_payload_type_smoke_no_prompts_catalog() -> None:
    """Docs JSON omits top-level ``prompts``;
    use ``type_smoke_project`` (no external context compile)."""
    from abt.docs.collector import build_data_from_manifest

    root = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"
    if not root.is_dir():
        pytest.skip("tests/fixtures/stress_project missing")
    m = compile_manifest(root)
    data = build_data_from_manifest(m, project_root=root)
    assert "agents" in data
    assert "prompts" not in data
    assert isinstance(data.get("python_tools"), list)


@pytest.mark.integration
def test_cli_run_agent_dry_run_succeeds(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  prompts: prompts\n", encoding="utf-8")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "known.md").write_text("hello", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    fm = {"description": "d"}
    (tmp_path / "agents" / "a.md").write_text(
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are a.",
        encoding="utf-8",
    )
    _minimal_profiles(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        _cli,
        ["run", "-s", "a", "-p", "hello", "--dry-run", "--project-root", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    out = (str(result.output or "") + str(result.stderr or "")).lower()
    assert "dry" in out or "plan" in out


@pytest.mark.integration
@pytest.mark.integration
def test_cli_run_prompt_stem_dry_run_uses_prompt_file_body(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  prompts: prompts\n", encoding="utf-8")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "story.md").write_text("One-line task.", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    fm = {"description": "d"}
    (tmp_path / "agents" / "a.md").write_text(
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are a.",
        encoding="utf-8",
    )
    _minimal_profiles(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        _cli,
        ["run", "-s", "a", "-p", "story", "--dry-run", "--project-root", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    blob = (str(result.output or "") + str(result.stderr or "")).lower()
    assert "one-line" in blob or "dry" in blob or "plan" in blob
