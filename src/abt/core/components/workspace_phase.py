"""Workspace preparation / finalization helpers for :mod:`abt.core.orchestrator`.

Split from ``orchestrator.py`` to keep that module focused on the agent
execution loop (``_execute_agent_in_workspace_core`` / ``_run_agent_in_workspace``
/ ``run_agent``). The helpers here own:

- per-run ID generation + sanitization,
- :func:`~abt.core.components.workspace_manager.prepare_workspace` invocation + :class:`RunLogger` attach/detach,
- :class:`StreamProcessor` selection,
- dependency-chain token footnote bookkeeping,
- final artifact writing and ``[RUN] END`` log emission.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from abt.contracts.sinks import RunOutputSink
from abt.contracts.types import RunResult
from abt.core.components.artifact_writer import ArtifactWriter
from abt.core.components.run_logger import RunLogger
from abt.core.components.stream_processor import StreamProcessor, _resolve_footnote_config
from abt.core.components.workspace_manager import PreparedWorkspace, prepare_workspace
from abt.infra.io.path_sanitize import safe_path_segment
from abt.infra.io.workspace import agent_run_dir_var, create_run_dir, unregister_active_run_dir
from abt.infra.stream_adapter import FootnoteConfig, _render_list
from abt.infra.token_usage_format import tokens_in_out_phrase
from abt.log import get_logger
from abt.runtime import AgentConfig

__all__ = [
    "AgentRunStreamState",
    "AgentWorkspacePhase",
    "attach_dep_chain_context",
    "finalize_agent_workspace_run",
    "prepare_agent_workspace_phase",
    "write_agent_run_artifacts",
]

logger = get_logger(__name__)

_artifact_writer = ArtifactWriter()


@dataclass(slots=True)
class AgentWorkspacePhase:
    """Prepared workspace, logging, and stream processor for one agent run."""

    rid: str
    prepared: PreparedWorkspace
    workspace_dir: Path
    sink: RunOutputSink
    logs_dir: Path
    model_id: str | None
    file_logger: RunLogger
    config_name: str
    processor: StreamProcessor


@dataclass(slots=True)
class AgentRunStreamState:
    """Mutable cross-phase state for dependency results and head-stream span timing."""

    deps_for_head: tuple[RunResult, ...] = ()
    head_span_started: bool = False
    head_t0: float = 0.0


def prepare_agent_workspace_phase(
    config: AgentConfig,
    *,
    run_id: str | None,
    run_results_dir: Path,
    output_sink: RunOutputSink | None,
    enable_run_log: bool,
    enable_file_logging: bool,
    stream_processor: StreamProcessor | None,
    default_stream_processor: StreamProcessor,
) -> AgentWorkspacePhase:
    """Materialize the workspace, sink, and loggers for a single agent run."""
    from abt.infra.run_identity import get_run_id

    rid_raw = run_id
    if rid_raw is None:
        invocation = get_run_id()
        if invocation:
            rid_raw = invocation
        else:
            rid_raw = datetime.now(UTC).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    rid = safe_path_segment(rid_raw)
    if rid != rid_raw:
        logger.warning("Sanitized run_id for filesystem paths: %r -> %r", rid_raw, rid)

    # Create the per-run directory.  All artifacts (run.log, run_results.json,
    # dag_summary.json) are written here; the shared run_results_dir only
    # contains these per-run subdirectories.
    run_dir = run_results_dir / rid
    create_run_dir(run_dir)

    prepared = prepare_workspace(
        run_dir,
        rid,
        output_sink=output_sink,
        enable_run_log=enable_run_log,
    )
    workspace_dir = prepared.workspace_dir
    sink = prepared.sink
    logs_dir = workspace_dir / "logs"
    model_id_raw = getattr(config, "model_id", None)
    model_id = str(model_id_raw).strip() if model_id_raw else None
    file_logger = RunLogger(
        logs_dir,
        enabled=enable_file_logging,
        cli_log_handler_active=os.environ.get("ABT_CLI_LOG_HANDLER_ACTIVE") == "1",
    )
    file_logger.attach()
    processor = stream_processor if stream_processor is not None else default_stream_processor
    config_name = getattr(config, "name", "unknown_agent")
    return AgentWorkspacePhase(
        rid=rid,
        prepared=prepared,
        workspace_dir=workspace_dir,
        sink=sink,
        logs_dir=logs_dir,
        model_id=model_id,
        file_logger=file_logger,
        config_name=config_name,
        processor=processor,
    )


def attach_dep_chain_context(
    rr: RunResult,
    *,
    dep_results: tuple[RunResult, ...],
    agent_name: str,
) -> RunResult:
    """Set ``dep_results`` / ``agent_name``; roll agents/tools/skills/tokens up into one footnote.

    A dep chain (a node's upstream predecessors)
    runs as separate top-level agent runs, each with its own agent-delegation/tool/skill
    telemetry — without this, only the head/target's own (often empty, e.g. a formatter-style
    router target) telemetry would surface, silently dropping whatever the deps/source actually
    did (including any subagents *they* delegated to).
    Per-agent token counts are shown on Rich progress rows; the footnote keeps a single
    chain total and drops the redundant head-only ``Tokens used:`` stream line.

    ``RunResult.agents_used``/``tools_used``/``skills_used`` (used for ``run_results.json`` and
    other programmatic consumers) always get the full untruncated chain — only the rendered
    footnote *text* honors ``config.footnote`` (``enabled``/``max_items``), mirroring how
    the single-node footnote already treats ``StreamRunOutcome.tools_used`` vs its
    rendered line.
    """
    out = replace(rr, dep_results=dep_results, agent_name=agent_name)
    if not dep_results:
        return out
    if not rr.dep_results:  # first rollup: tools_used/agents_used are still this node's own
        out = replace(out, own_tools_used=rr.tools_used, own_agents_used=rr.agents_used)
    agents, tools, skills = out.total_agents_used, out.total_tools_used, out.total_skills_used
    out = replace(out, agents_used=agents, tools_used=tools, skills_used=skills)
    tin, tout = out.total_input_tokens, out.total_output_tokens
    prev = (out.footnote or "").strip()
    dropped_prefixes = ("Tokens used:", "Total tokens:", "Skills used:", "Tools used:", "Agents called:")
    kept = [ln for ln in prev.split("\n") if ln.strip() and not ln.strip().startswith(dropped_prefixes)]
    cfg = _resolve_footnote_config() or FootnoteConfig()
    rendered_agents = _render_list(list(agents), cfg.agents)
    if rendered_agents:
        kept.append("Agents called: " + rendered_agents)
    rendered_skills = _render_list(list(skills), cfg.skills)
    if rendered_skills:
        kept.append("Skills used: " + rendered_skills)
    rendered_tools = _render_list(list(tools), cfg.tools)
    if rendered_tools:
        kept.append("Tools used: " + rendered_tools)
    if cfg.tokens.enabled and (tin > 0 or tout > 0):
        kept.append(f"Tokens used: {tokens_in_out_phrase(tin, tout)}")
    return replace(out, footnote="\n".join(kept).strip())


def write_agent_run_artifacts(
    *,
    run_results_dir: Path,
    workspace_dir: Path,
    run_id: str,
    agent_name: str,
    prompt: str,
    result: RunResult,
    started_at: float,
    model_id: str | None,
    write_run_result_json: bool,
) -> None:
    """Write the run files so agent handlers (e.g. ``UploadArtifacts``) find them in the run dir.

    The finalize step rewrites them afterwards to add the handler records.
    """
    _artifact_writer.write_artifacts(
        run_results_dir=run_results_dir,
        workspace_dir=workspace_dir,
        run_id=run_id,
        agent_name=agent_name,
        prompt=prompt,
        result=result,
        started_at=started_at,
        model_id=model_id,
        write_run_result_json=write_run_result_json,
        announce=False,
    )


def finalize_agent_workspace_run(
    *,
    run_results_dir: Path,
    workspace_dir: Path,
    run_id: str,
    agent_name: str,
    prompt: str,
    result: RunResult,
    started_at: float,
    model_id: str | None,
    write_run_result_json: bool,
    file_logger: RunLogger,
    token_run_dir: object,
) -> None:
    """Write artifacts, emit end log, detach loggers, reset context vars."""
    elapsed = time.monotonic() - started_at
    _artifact_writer.write_artifacts(
        run_results_dir=run_results_dir,
        workspace_dir=workspace_dir,
        run_id=run_id,
        agent_name=agent_name,
        prompt=prompt,
        result=result,
        started_at=started_at,
        model_id=model_id,
        write_run_result_json=write_run_result_json,
    )
    chain_msg = ""
    if result.dep_results:
        chain_msg = f" chain_tokens={result.total_input_tokens}/{result.total_output_tokens}"
    logger.info(
        "[RUN] END agent=%r run_id=%s ok=%s elapsed=%.2fs tokens=%d/%d%s warning=%s",
        agent_name,
        run_id,
        result.ok,
        elapsed,
        result.input_tokens,
        result.output_tokens,
        chain_msg,
        result.warning or "",
    )
    file_logger.detach()
    agent_run_dir_var.reset(token_run_dir)
    unregister_active_run_dir(run_results_dir)
