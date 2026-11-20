"""Workspace layout (run_results + sinks) for a run."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from abt.contracts.sinks import RunOutputSink
from abt.infra.io.workspace import workspace_dir_from_run_results_dir
from abt.log import get_logger
from abt.output.sink import FileOutputSink, NullRunOutputSink, TeeOutputSink

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PreparedWorkspace:
    """Filesystem and sink state after :func:`prepare_workspace`."""

    run_id: str
    workspace_dir: Path
    run_results_dir: Path
    sink: RunOutputSink
    file_sink: FileOutputSink | None


def build_output_sinks(
    run_results_dir: Path,
    *,
    enable_run_log: bool,
    output_sink: RunOutputSink | None,
    run_id: str = "run",
) -> tuple[RunOutputSink, FileOutputSink | None]:
    """Return ``(active_sink, file_sink_or_none)`` for the orchestration loop."""
    if not enable_run_log:
        logger.debug("[WORKSPACE] run.log capture disabled")
        return output_sink or NullRunOutputSink(), None
    file_sink = FileOutputSink(run_results_dir / "run.log", run_id=run_id)
    if output_sink is not None:
        logger.debug("[WORKSPACE] using TeeOutputSink with run.log at %s", run_results_dir / "run.log")
        return TeeOutputSink(output_sink, file_sink), file_sink
    logger.debug("[WORKSPACE] using FileOutputSink at %s", run_results_dir / "run.log")
    return file_sink, file_sink


def prepare_workspace(
    run_results_dir: Path,
    run_id: str,
    *,
    output_sink: RunOutputSink | None,
    enable_run_log: bool,
) -> PreparedWorkspace:
    """Prepare run_results layout and stdout/file sinks."""
    logger.info(
        "[WORKSPACE] Preparing workspace for run_id=%s (run_results_dir=%s, run_log=%s)",
        run_id,
        run_results_dir,
        enable_run_log,
    )
    run_results_dir.mkdir(parents=True, exist_ok=True)
    workspace_dir = workspace_dir_from_run_results_dir(run_results_dir)
    logger.debug("[WORKSPACE] resolved workspace_dir=%s", workspace_dir)
    sink, file_sink = build_output_sinks(
        run_results_dir,
        enable_run_log=enable_run_log,
        output_sink=output_sink,
        run_id=run_id,
    )
    logger.debug("[WORKSPACE] output sink ready (file_sink=%s)", bool(file_sink))
    return PreparedWorkspace(
        run_id=run_id,
        workspace_dir=workspace_dir,
        run_results_dir=run_results_dir,
        sink=sink,
        file_sink=file_sink,
    )
