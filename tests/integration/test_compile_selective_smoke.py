"""Smoke and integration checks for selective compile (-s) and lazy external context."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from abt.artifacts import compile_manifest
from abt.cli import _cli


@pytest.fixture(autouse=True)
def _clear_agent_workspace_dir_between_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """``ProjectContext.apply_env`` sets process-global ``AGENT_WORKSPACE_DIR``; a prior test's
    temp project must not leak into a later ``CliRunner`` invoke that expects workspace = project root.
    """
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def _selector_root() -> Path:
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "selector_project"


def _write_agent(root: Path, filename: str, *, body: str) -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm = {"description": "d"}
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body
    (agents_dir / filename).write_text(text, encoding="utf-8")


@pytest.mark.integration
def test_cli_compile_select_smoke_minimal_project_no_mcp(tmp_path: Path) -> None:
    """End-to-end ``abt compile -s`` without MCP (no ``mcps`` dir)."""
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  prompts: prompts\n",
        encoding="utf-8",
    )
    (tmp_path / "prompts").mkdir()
    _write_agent(tmp_path, "plain.md", body="You are plain.")
    _write_agent(
        tmp_path,
        "ext.md",
        body='{{ context.confluence("x", page_id="1", space="S") }}',
    )
    runner = CliRunner()
    result = runner.invoke(_cli, ["compile", "-s", "plain", "--project-root", str(tmp_path)])
    out = (result.output or "") + (result.stderr or "")
    assert result.exit_code == 0, out
    assert "selective" in out.lower()


@pytest.mark.integration
def test_selective_alpha_skips_external_context_snapshot() -> None:
    """alpha has no Confluence/S3 refs; full compile materializes external context from other agents.

    Uses the same bootstrap as ``abt compile`` (``activate_project``) so MCP validation matches the CLI.
    """
    root = _selector_root()
    try:
        from abt.runtime_context import activate_project

        activate_project(root, profiles_dir=None, target=None)
    except (FileNotFoundError, ValueError):
        pass

    full = compile_manifest(root)
    selective = compile_manifest(root, compile_selector="alpha")

    full_ext = {c.name for c in full.contexts if c.provider in ("confluence", "s3")}
    sel_ext = {c.name for c in selective.contexts if c.provider in ("confluence", "s3")}
    assert sel_ext == set(), f"selective alpha should not pull external contexts, got {sel_ext!r}"
    assert len(full_ext) >= 1, f"full compile should include mocked external context, got {full_ext!r}"


@pytest.mark.integration
def test_cli_compile_select_alpha_smoke() -> None:
    """``abt compile -s alpha`` against the selector fixture project."""
    root = _selector_root()
    runner = CliRunner()
    result = runner.invoke(_cli, ["compile", "-s", "alpha", "--project-root", str(root)])
    out = (result.output or "") + (result.stderr or "")
    assert result.exit_code == 0, out
    assert "alpha" in out.lower()
    assert "selective" in out.lower()
    man_path = root / "target" / "manifest.json"
    data = json.loads(man_path.read_text(encoding="utf-8"))
    # manifest.json always describes the whole project — a selector narrows what
    # gets *compiled* (`compiled: true`), never what appears in the artifact.
    assert "alpha" in data["agents"], "selective compile manifest must still include the -s closure"
    assert data["agents"]["alpha"].get("compiled", True) is True
    uncompiled = [n for n, a in data["agents"].items() if n != "alpha" and not a.get("compiled", True)]
    assert uncompiled, "expected at least one agent left uncompiled by this selector"
