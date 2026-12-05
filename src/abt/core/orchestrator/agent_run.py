"""Per-run workspace lifecycle: ContextVar binding, hooks, artifact finalize."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from abt.checkpoint import CheckpointSpec
from abt.contracts.confirmation import ConfirmationGate, current_confirmation_gate
from abt.contracts.sinks import RunOutputSink, current_node_success_sink
from abt.contracts.steering import steering_scope
from abt.contracts.tools import isolated_run_scope
from abt.contracts.types import RunResult
from abt.core.components.stream_processor import StreamProcessor
from abt.core.components.workspace_phase import (
    AgentRunStreamState,
    AgentWorkspacePhase,
    attach_dep_chain_context,
    finalize_agent_workspace_run,
    prepare_agent_workspace_phase,
    write_agent_run_artifacts,
)
from abt.core.orchestrator._shared import stream_processor as default_stream_processor
from abt.core.orchestrator.head_execution import execute_agent_in_workspace_core
from abt.infra.io.workspace import agent_run_dir_var, register_active_run_dir
from abt.infra.llm.image_support import ImageAttachment
from abt.log import get_logger
from abt.runtime import AgentConfig

logger = get_logger(__name__)


def _prepare_agent_workspace_phase(
    config: AgentConfig,
    *,
    run_id: str | None,
    run_results_dir: Path,
    output_sink: RunOutputSink | None,
    _enable_run_log: bool,
    _enable_file_logging: bool,
    stream_processor: StreamProcessor | None,
) -> AgentWorkspacePhase:
    return prepare_agent_workspace_phase(
        config,
        run_id=run_id,
        run_results_dir=run_results_dir,
        output_sink=output_sink,
        enable_run_log=_enable_run_log,
        enable_file_logging=_enable_file_logging,
        stream_processor=stream_processor,
        default_stream_processor=default_stream_processor,
    )


async def run_agent_in_workspace(
    config: AgentConfig,
    prompt: str,
    *,
    thread_context: str | None,
    output_sink: RunOutputSink | None,
    deadline_check: Callable[[], bool] | None,
    thread_id: str | None,
    run_results_dir: Path,
    run_id: str | None = None,
    _enable_file_logging: bool = True,
    _enable_run_log: bool = True,
    _write_run_result_artifact: bool = True,
    stream_processor: StreamProcessor | None = None,
    skip_handlers: bool = False,
    confirmation_gate: ConfirmationGate | None = None,
    checkpoint_spec: CheckpointSpec | None = None,
    source_thread_keys: list[str] | None = None,
    extra_dep_results: tuple[RunResult, ...] = (),
    images: list[ImageAttachment] | None = None,
) -> RunResult:
    phase = _prepare_agent_workspace_phase(
        config,
        run_id=run_id,
        run_results_dir=run_results_dir,
        output_sink=output_sink,
        _enable_run_log=_enable_run_log,
        _enable_file_logging=_enable_file_logging,
        stream_processor=stream_processor,
    )
    rid = phase.rid
    workspace_dir = phase.workspace_dir
    sink = phase.sink
    model_id = phase.model_id
    file_logger = phase.file_logger
    processor = phase.processor
    config_name = phase.config_name

    run_dir = phase.prepared.run_results_dir
    stream_stopped = False
    started_at = time.monotonic()
    run_result = RunResult(
        ok=False,
        error="Agent invocation failed",
        agent_name=config_name,
    )

    def _safe_stop_stream(markdown_text: str | None = None) -> None:
        nonlocal stream_stopped
        if stream_stopped:
            return
        try:
            sink.stop_stream(markdown_text)
        except Exception:
            logger.exception("Failed to stop output stream")
        finally:
            stream_stopped = True

    stream_state = AgentRunStreamState()
    # Everything after these two contextvar sets runs under one try/finally: a cancelled task
    # (``CancelledError``) or Ctrl-C (``KeyboardInterrupt``) is not an ``Exception``, so without
    # it the run dir stayed registered (unprunable), the contextvars leaked and no
    # ``run_result.json`` was written.
    token_run_dir = agent_run_dir_var.set(run_dir)
    token_gate = current_confirmation_gate.set(confirmation_gate)
    # Isolated tool environments live as long as the run, handlers included, and are wiped in the finally below; inside
    # an invocation that already opened a scope (a workflow, a runner call) they are shared and wiped with it.
    isolated_run = ExitStack()
    isolated_run.enter_context(isolated_run_scope())
    try:
        # Protect this dir from the watch worker's retention sweep for the run's
        # lifetime; dropped in finalize_agent_workspace_run.
        register_active_run_dir(run_dir)
        # Opens the conversation to messages sent mid-run (see abt.contracts.steering), unless this agent turned
        # the middleware that reads them off, so ``steer`` never accepts a message nothing will deliver.
        # A no-op inside a workflow's own scope.
        steerable = any("steering" in entry for entry in getattr(config, "middleware_declarations", None) or [])
        isolated_run.enter_context(steering_scope(thread_id if steerable else None))
        logger.info(
            "[RUN] START agent=%r run_id=%s model=%s subagents=%d",
            config_name,
            rid,
            model_id or "default",
            len(getattr(config, "subagents", []) or []),
        )
        try:
            run_result = await execute_agent_in_workspace_core(
                config,
                prompt,
                thread_context=thread_context,
                thread_id=thread_id,
                run_results_dir=run_dir,
                rid=rid,
                deadline_check=deadline_check,
                stream_processor=stream_processor,
                processor=processor,
                config_name=config_name,
                sink=sink,
                safe_stop_stream=_safe_stop_stream,
                stream_state=stream_state,
                checkpoint_spec=checkpoint_spec,
                source_thread_keys=source_thread_keys,
                run_in_workspace=run_agent_in_workspace,
                extra_dep_results=extra_dep_results,
                images=images,
            )
        except Exception as exc:
            logger.exception("Agent orchestration failed")
            run_result = _failed_run_result(
                f"Agent invocation failed: {str(exc).strip() or type(exc).__name__}",
                config_name=config_name,
                sink=sink,
                stream_state=stream_state,
                safe_stop_stream=_safe_stop_stream,
            )
        if not skip_handlers:
            try:
                import abt.core.orchestrator as orchestrator_pkg

                write_agent_run_artifacts(
                    run_results_dir=run_dir,
                    workspace_dir=workspace_dir,
                    run_id=rid,
                    agent_name=config_name,
                    prompt=prompt,
                    result=run_result,
                    started_at=started_at,
                    model_id=model_id,
                    write_run_result_json=_write_run_result_artifact,
                )

                run_result = await orchestrator_pkg.dispatch_agent_handlers_if_configured(
                    config,
                    run_result,
                    run_id=rid,
                    run_results_dir=str(run_dir),
                )
            except Exception:
                logger.exception("Handler dispatch raised after agent run; continuing to finalize")
        run_result = replace(run_result, run_id=rid, workspace_run_id=rid)
        if run_result.ok:
            node_success_sink = current_node_success_sink.get()
            if node_success_sink is not None:
                try:
                    transformed = await node_success_sink(run_result)
                    if transformed is not None:
                        run_result = transformed
                except Exception:
                    # Fire-and-forget by contract (NodeSuccessSink docstring): a sink that itself raises
                    # must never abort the agent run. Transformer failures are handled in the sink and
                    # come back as an ``ok=False``/withheld result, not as an exception.
                    logger.exception("Node-success sink raised for agent %r (run_id=%s)", config_name, rid)
        return run_result
    except BaseException as exc:
        # Cancellation / interrupt: record it, then let it propagate unchanged.
        logger.warning("[RUN] agent=%r run_id=%s cancelled (%s)", config_name, rid, type(exc).__name__)
        run_result = replace(
            _failed_run_result(
                f"Agent run cancelled ({type(exc).__name__})",
                config_name=config_name,
                sink=sink,
                stream_state=stream_state,
                safe_stop_stream=_safe_stop_stream,
            ),
            warning="cancelled",
            run_id=rid,
            workspace_run_id=rid,
        )
        raise
    finally:
        current_confirmation_gate.reset(token_gate)
        isolated_run.close()
        finalize_agent_workspace_run(
            run_results_dir=run_dir,
            workspace_dir=workspace_dir,
            run_id=rid,
            agent_name=config_name,
            prompt=prompt,
            result=run_result,
            started_at=started_at,
            model_id=model_id,
            write_run_result_json=_write_run_result_artifact,
            file_logger=file_logger,
            token_run_dir=token_run_dir,
        )


def _failed_run_result(
    message: str,
    *,
    config_name: str,
    sink: RunOutputSink,
    stream_state: AgentRunStreamState,
    safe_stop_stream: Callable[[str | None], None],
) -> RunResult:
    """Close the head's progress span + stream and build the failed :class:`RunResult`."""
    elapsed = max(0.0, time.monotonic() - stream_state.head_t0) if stream_state.head_span_started else 0.0
    if stream_state.head_span_started:
        try:
            sink.end_agent_span(config_name, elapsed_s=elapsed, ok=False, error=message)
        except Exception:
            logger.exception("Failed to end agent progress span")
    safe_stop_stream(None)
    if len(message) > 2000:
        message = message[:1997] + "..."
    return attach_dep_chain_context(
        RunResult(ok=False, error=message, elapsed_seconds=elapsed),
        dep_results=stream_state.deps_for_head,
        agent_name=config_name,
    )
