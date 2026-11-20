"""Run artifacts are written before and after handlers but announced once at INFO."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from abt.core.components.types import RunResult
from abt.core.components.workspace_phase import finalize_agent_workspace_run, write_agent_run_artifacts
from abt.infra.io.workspace import agent_run_dir_var


class _NoopLogger:
    def detach(self) -> None:
        pass


def test_artifacts_are_announced_once_per_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    common = {
        "run_results_dir": tmp_path,
        "workspace_dir": tmp_path,
        "run_id": "run_x",
        "agent_name": "a",
        "prompt": "p",
        "result": RunResult(ok=True, text="ok"),
        "started_at": time.monotonic(),
        "model_id": None,
        "write_run_result_json": True,
    }
    with caplog.at_level(logging.INFO, logger="abt.core.components.artifact_writer"):
        write_agent_run_artifacts(**common)
        assert (tmp_path / "run_results.json").is_file()
        finalize_agent_workspace_run(**common, file_logger=_NoopLogger(), token_run_dir=agent_run_dir_var.set(tmp_path))

    announced = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and "[ARTIFACT]" in r.getMessage()]
    assert len([m for m in announced if "run_results.json" in m]) == 1
    assert len([m for m in announced if "dag_summary.json" in m]) == 1
