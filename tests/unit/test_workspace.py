"""Tests for abt.infra.io.workspace run-results resolution.

Guards the workspace semantics:
- workspace = base dir where target/ lives (default = project root)
- run_results_dir = workspace / target / run_results  (always)
- AGENT_WORKSPACE_DIR overrides workspace, NOT run_results_dir directly
- context-var override returns a resolved absolute path
- non-writable paths raise RuntimeError immediately
"""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.infra.io import workspace as ws

# ---------------------------------------------------------------------------
# Default resolution
# ---------------------------------------------------------------------------


def test_run_results_dir_from_workspace_none_and_empty() -> None:
    assert ws.run_results_dir_from_workspace(None) is None
    assert ws.run_results_dir_from_workspace("") is None
    assert ws.run_results_dir_from_workspace("   ") is None


def test_run_results_dir_from_workspace_resolves_under_target(tmp_path: Path) -> None:
    base = tmp_path / "myws"
    expected = (base / "target" / "run_results").resolve()
    assert ws.run_results_dir_from_workspace(base) == expected


def test_default_is_under_artifacts_run_results(tmp_path, monkeypatch):
    """Without any env override, run_results lives at <cwd>/target/run_results."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    expected = (tmp_path / "target" / "run_results").resolve()
    assert ws.get_run_results_dir() == expected
    assert expected.is_dir()


def test_default_never_contains_workspace_segment(tmp_path, monkeypatch):
    """Regression: the old 'target/workspace/run_results' nesting must not reappear."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    result = ws.get_run_results_dir()
    assert "target/workspace" not in str(result)


# ---------------------------------------------------------------------------
# ABT_PROJECT_ROOT
# ---------------------------------------------------------------------------


def test_respects_abt_project_root(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(proj))
    monkeypatch.chdir(tmp_path)

    expected = (proj / "target" / "run_results").resolve()
    assert ws.get_run_results_dir() == expected


# ---------------------------------------------------------------------------
# AGENT_WORKSPACE_DIR
# ---------------------------------------------------------------------------


def test_agent_workspace_dir_sets_workspace_base(tmp_path, monkeypatch):
    """AGENT_WORKSPACE_DIR changes workspace base; run_results is under it."""
    workspace = tmp_path / "custom_ws"
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(workspace))
    monkeypatch.chdir(tmp_path)

    got = ws.get_run_results_dir()
    assert got == (workspace / "target" / "run_results").resolve()
    assert got.is_dir()


def test_agent_workspace_dir_is_not_used_as_run_results_directly(tmp_path, monkeypatch):
    """AGENT_WORKSPACE_DIR must NOT be used as run_results_dir itself (old bug)."""
    workspace = tmp_path / "my_workspace"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(workspace))
    monkeypatch.chdir(tmp_path)

    got = ws.get_run_results_dir()
    assert got != workspace.resolve(), "AGENT_WORKSPACE_DIR should be workspace base, not run_results_dir"
    assert got == (workspace / "target" / "run_results").resolve()


def test_probe_file_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.chdir(tmp_path)

    got = ws.get_run_results_dir()
    assert (got / ".abt_run_results_write_probe").exists() is False


# ---------------------------------------------------------------------------
# Non-writable paths
# ---------------------------------------------------------------------------


def test_raises_when_not_writable(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    workspace = blocked / "inside"
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(workspace))

    with pytest.raises(RuntimeError, match="Cannot create run-results"):
        ws.get_run_results_dir()


# ---------------------------------------------------------------------------
# Context-var override
# ---------------------------------------------------------------------------


def test_context_var_override_wins(tmp_path, monkeypatch):
    """agent_run_dir_var must win for get_agent_run_dir() without filesystem side effects."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    explicit = tmp_path / "per_run_dir"
    token = ws.agent_run_dir_var.set(explicit)
    try:
        assert ws.get_agent_run_dir() == explicit.resolve()
    finally:
        ws.agent_run_dir_var.reset(token)


def test_context_var_override_resolves_relative_path(tmp_path, monkeypatch):
    """agent_run_dir_var relative paths must be resolved to absolute."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    relative = Path("rel/run_results/rid")
    token = ws.agent_run_dir_var.set(relative)
    try:
        got = ws.get_agent_run_dir()
        assert got.is_absolute()
        assert got == (tmp_path / relative).resolve()
    finally:
        ws.agent_run_dir_var.reset(token)


def test_context_var_override_resolves_symlinks(tmp_path, monkeypatch):
    """agent_run_dir_var symlink paths must be resolved."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    real = tmp_path / "real_dir"
    real.mkdir()
    link = tmp_path / "link_dir"
    link.symlink_to(real)
    token = ws.agent_run_dir_var.set(link)
    try:
        got = ws.get_agent_run_dir()
        assert got == real.resolve()
    finally:
        ws.agent_run_dir_var.reset(token)


# ---------------------------------------------------------------------------
# Invariant: run_results always under target/
# ---------------------------------------------------------------------------


def test_path_structure_always_contains_artifacts_run_results(tmp_path, monkeypatch):
    """No matter the env, the default path must end with .../target/run_results."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    result = ws.get_run_results_dir()
    assert result.parent.name == "target"
    assert result.name == "run_results"


def test_path_structure_with_workspace_override(tmp_path, monkeypatch):
    ws_base = tmp_path / "override_ws"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(ws_base))

    result = ws.get_run_results_dir()
    assert result.parent.name == "target"
    assert result.name == "run_results"
    assert str(ws_base.resolve()) in str(result)


# ---------------------------------------------------------------------------
# workspace_dir_from_run_results_dir (orchestration)
# ---------------------------------------------------------------------------


def test_workspace_from_run_results_default_layout(tmp_path):
    rr = tmp_path / "ws" / "target" / "run_results"
    assert ws.workspace_dir_from_run_results_dir(rr) == (tmp_path / "ws").resolve()


def test_workspace_from_run_results_nested_under_run_results(tmp_path):
    """Dependency nodes' run_results use subdirs under target/run_results; workspace root still resolves."""
    rr = tmp_path / "ws" / "target" / "run_results" / "_seq_deps" / "leaf_a"
    assert ws.workspace_dir_from_run_results_dir(rr) == (tmp_path / "ws").resolve()


def test_workspace_from_run_results_falls_back_to_agent_workspace_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "custom"))
    rr = tmp_path / "orphan" / "run_results"
    assert ws.workspace_dir_from_run_results_dir(rr) == (tmp_path / "custom").resolve()


def test_workspace_from_run_results_falls_back_to_abt_project_root(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    proj = tmp_path / "proj"
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(proj))
    rr = tmp_path / "orphan" / "run_results"
    assert ws.workspace_dir_from_run_results_dir(rr) == proj.resolve()
