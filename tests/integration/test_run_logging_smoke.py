from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from abt import AgentBuildTool
from abt.core.components.stream_processor import StreamRunOutcome


def _stub_profiles_dir(tmp_path: Path) -> Path:
    """``tests/fixtures/stress_project/profiles.yaml`` is gitignored; CI checkouts have no file."""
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


@pytest.mark.integration
def test_run_creates_logs_and_run_results_artifacts(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    manifest = type_smoke_manifest
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )

    with patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()):
        with patch(
            "abt.core.components.stream_processor.run_agent_stream",
            new=AsyncMock(return_value=StreamRunOutcome(True, "fn", "ok", False, ("tool_x",), 10, 5)),
        ):
            result = asyncio.run(factory.run_by_name("model-leaf", "hello"))

    assert result.ok is True
    runs_root = tmp_path / "target" / "run_results"
    # Artifacts are inside the per-run subdir (runs_root/<run_id>/).
    run_subdirs = [p for p in runs_root.iterdir() if p.is_dir()]
    assert len(run_subdirs) == 1, f"Expected 1 per-run subdir, got: {[p.name for p in run_subdirs]}"
    run_dir = run_subdirs[0]
    assert (run_dir / "run.log").is_file()
    assert (run_dir / "run_results.json").is_file()
    assert (run_dir / "dag_summary.json").is_file()
    assert (tmp_path / "logs" / "abt.log").is_file()

    payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
    assert payload["result"]["ok"] is True
    assert payload["result"]["tools_used"] == ["tool_x"]
    assert payload["result"]["total_input_tokens"] == 10
    assert payload["result"]["total_output_tokens"] == 5
    assert "run_id" in payload["metadata"]


@pytest.mark.integration
def test_contract_smoke_leaf_run_writes_structured_to_run_results(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    """``contract-smoke-leaf`` uses ``contracts/smoke_answer.py``; orchestrator fills ``structured`` in JSON."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    manifest = type_smoke_manifest
    assert manifest.agents["contract-smoke-leaf"].output_schema == "smoke_answer.SmokeAnswer"
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )
    contract_json = '{"message": "log-smoke-contract", "score": 0.5}'
    with patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()):
        with patch(
            "abt.core.components.stream_processor.run_agent_stream",
            new=AsyncMock(return_value=StreamRunOutcome(True, "", contract_json, False, (), 0, 0)),
        ):
            result = asyncio.run(factory.run_by_name("contract-smoke-leaf", "hello"))

    assert result.ok is True
    assert result.structured == {"message": "log-smoke-contract", "score": 0.5}
    runs_root = tmp_path / "target" / "run_results"
    run_subdirs = [p for p in runs_root.iterdir() if p.is_dir()]
    assert len(run_subdirs) == 1
    run_dir = run_subdirs[0]
    assert (run_dir / "dag_summary.json").is_file()
    payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
    assert payload["result"]["structured"] == {"message": "log-smoke-contract", "score": 0.5}


@pytest.mark.integration
def test_abt_log_accumulates_between_runs(
    type_smoke_root: Path, type_smoke_manifest, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    manifest = type_smoke_manifest
    factory = AgentBuildTool(
        project_root=type_smoke_root,
        manifest=manifest,
        profiles_dir=_stub_profiles_dir(tmp_path),
    )
    marker_state = {"count": 0}

    async def _stream_side_effect(**_kwargs):
        marker_state["count"] += 1
        logging.getLogger("abt.runtime").info("RUN_MARKER_%d", marker_state["count"])
        return StreamRunOutcome(True, "", "ok", False, (), 0, 0)

    with patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()):
        with patch(
            "abt.core.components.stream_processor.run_agent_stream",
            new=AsyncMock(side_effect=_stream_side_effect),
        ):
            first = asyncio.run(factory.run_by_name("model-leaf", "hello"))
            second = asyncio.run(factory.run_by_name("model-leaf", "hello"))

    assert first.ok is True
    assert second.ok is True

    content = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert content.index("RUN_MARKER_1") < content.index("RUN_MARKER_2")
