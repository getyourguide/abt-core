"""Integration tests for per-run workspace isolation.

These tests verify that the orchestrator scopes /workspace/ to a per-run
subdirectory (run_results_dir/<run_id>/) so runs cannot see each other's files.

Tests are written against the NEW expected behavior and will fail until
the implementation is complete.

Guard conditions tested:
- Artifacts (run_results.json, dag_summary.json, run.log) are written inside
  a per-run subdirectory under target/run_results/<run_id>/
- Two sequential runs produce separate, non-overlapping artifact dirs
- MCP offload files land inside the per-run dir (not the shared parent)
- The shared target/run_results/ parent contains only run-id subdirectories
  after multiple runs (no flat artifacts at the top level)
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from abt import AgentBuildTool
from abt.core.components.stream_processor import StreamRunOutcome


def _stub_profiles_dir(tmp_path: Path) -> Path:
    pd = tmp_path / "profiles"
    pd.mkdir(parents=True, exist_ok=True)
    (pd / "profiles.yaml").write_text(
        yaml.safe_dump(
            {
                "example": {
                    "target": "dev",
                    "outputs": {
                        "dev": {
                            "type": "bedrock",
                            "model_id": "eu.anthropic.claude-haiku-4-5-20251001-v1:0",
                            "region": "eu-central-1",
                            "credentials": {},
                        }
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return pd


def _run_one(factory: AgentBuildTool, agent_name: str = "model-leaf"):
    with patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()):
        with patch(
            "abt.core.components.stream_processor.run_agent_stream",
            new=AsyncMock(return_value=StreamRunOutcome(True, "fn", "ok", False, ("tool_x",), 10, 5)),
        ):
            return asyncio.run(factory.run_by_name(agent_name, "hello"))


@pytest.mark.integration
def test_artifacts_written_inside_per_run_subdir(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    """run_results.json / dag_summary.json / run.log must live inside run_results_dir/<run_id>/."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=type_smoke_manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )

    result = _run_one(factory)
    assert result.ok is True

    runs_root = tmp_path / "target" / "run_results"
    assert runs_root.is_dir()

    # There must be at least one per-run subdirectory
    run_subdirs = [p for p in runs_root.iterdir() if p.is_dir()]
    assert len(run_subdirs) == 1, f"Expected exactly 1 run subdir, got: {[p.name for p in run_subdirs]}"

    run_dir = run_subdirs[0]

    # Artifacts live inside the per-run dir
    assert (run_dir / "run_results.json").is_file(), f"run_results.json missing from {run_dir}"
    assert (run_dir / "dag_summary.json").is_file(), f"dag_summary.json missing from {run_dir}"
    assert (run_dir / "run.log").is_file(), f"run.log missing from {run_dir}"

    # Top-level runs_root must NOT contain flat artifact files
    assert not (runs_root / "run_results.json").is_file(), (
        "run_results.json must be inside per-run subdir, not in shared parent"
    )
    assert not (runs_root / "dag_summary.json").is_file(), (
        "dag_summary.json must be inside per-run subdir, not in shared parent"
    )

    # run_id in metadata matches the subdir name
    payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
    assert payload["metadata"]["run_id"] == run_dir.name


@pytest.mark.integration
def test_two_runs_produce_separate_subdirs(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    """Each call to run_by_name must create an isolated subdirectory under target/run_results/."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=type_smoke_manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )

    r1 = _run_one(factory)
    r2 = _run_one(factory)

    assert r1.ok and r2.ok

    runs_root = tmp_path / "target" / "run_results"
    run_subdirs = sorted([p for p in runs_root.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime)
    assert len(run_subdirs) == 2, f"Expected exactly 2 run subdirs, got: {[p.name for p in run_subdirs]}"

    dir_a, dir_b = run_subdirs
    assert dir_a.name != dir_b.name, "Both runs must produce distinct subdirectory names"

    # Each dir has its own run_results.json
    assert (dir_a / "run_results.json").is_file()
    assert (dir_b / "run_results.json").is_file()

    payload_a = json.loads((dir_a / "run_results.json").read_text(encoding="utf-8"))
    payload_b = json.loads((dir_b / "run_results.json").read_text(encoding="utf-8"))
    assert payload_a["metadata"]["run_id"] != payload_b["metadata"]["run_id"], (
        "Two different runs must not share a run_id"
    )


@pytest.mark.integration
def test_mcp_offload_lands_inside_per_run_dir(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    """MCP offload files must be written to <per-run-dir>/mcp_outputs/ — not to the shared parent."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=type_smoke_manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )

    offloaded_paths: list[Path] = []

    original_write = Path.write_text

    def _spy_write(self: Path, text: str, *args, **kwargs):
        if "mcp_outputs" in str(self):
            offloaded_paths.append(self)
        return original_write(self, text, *args, **kwargs)

    with patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()):
        with patch(
            "abt.core.components.stream_processor.run_agent_stream",
            new=AsyncMock(return_value=StreamRunOutcome(True, "fn", "ok", False, (), 10, 5)),
        ):
            with patch.object(Path, "write_text", _spy_write):
                _run_one(factory)

    runs_root = tmp_path / "target" / "run_results"

    if offloaded_paths:
        for offload_path in offloaded_paths:
            # Must be under a per-run subdir, not directly under runs_root
            assert offload_path.is_relative_to(runs_root), f"{offload_path} not under runs_root"
            rel = offload_path.relative_to(runs_root)
            parts = rel.parts
            assert len(parts) >= 3, (
                f"Offload path {offload_path} must be runs_root/<run_id>/mcp_outputs/<file>, got depth {len(parts)}"
            )
            assert parts[1] == "mcp_outputs", f"Second component must be 'mcp_outputs', got {parts[1]}"
            # Ensure NOT directly at runs_root/mcp_outputs/
            assert parts[0] != "mcp_outputs", (
                f"Offload file landed at shared mcp_outputs/, not per-run dir: {offload_path}"
            )


@pytest.mark.integration
def test_run_results_dir_payload_contains_run_id_matching_subdir(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    """The run_id in run_results.json must match the name of the subdirectory it lives in."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=type_smoke_manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )

    result = _run_one(factory)
    assert result.ok

    runs_root = tmp_path / "target" / "run_results"
    run_subdirs = [p for p in runs_root.iterdir() if p.is_dir()]
    assert len(run_subdirs) == 1

    run_dir = run_subdirs[0]
    payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))

    assert payload["metadata"]["run_id"] == run_dir.name, (
        f"run_id in JSON ({payload['metadata']['run_id']!r}) must match subdir name ({run_dir.name!r})"
    )
