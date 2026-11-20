"""Choke-point helpers for compile, run, and MCP observability."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, TypeVar

from abt.contracts.events import (
    AgentRunFinished,
    AgentRunStarted,
    CompileStep,
    RunGuardrailTriggered,
    TokenUsage,
    WorkflowPhaseBegin,
    WorkflowPhaseEnd,
    emit,
)
from abt.infra.observability.config import is_observability_enabled
from abt.infra.observability.metrics import (
    record_agent_stream,
    record_compile_phase,
    record_mcp_cache,
    record_mcp_load,
)
from abt.infra.observability.otel import start_span
from abt.infra.run_identity import correlation_run_id, get_run_id
from abt.log import get_logger

if TYPE_CHECKING:
    from langchain_core.callbacks import BaseCallbackHandler

T = TypeVar("T")
logger = get_logger(__name__)


@contextmanager
def observe_compile_phase(phase_name: str) -> Iterator[None]:
    """Wrap one compile workflow phase with metrics, events, and an optional span."""
    if not is_observability_enabled():
        yield
        return
    run_id = get_run_id() or ""
    started = time.monotonic()
    emit(CompileStep(message=f"{phase_name}:start"))
    span_attrs: dict[str, str] = {"phase": phase_name}
    if run_id:
        span_attrs["abt.run_id"] = run_id
    with start_span("abt.compile.phase", attributes=span_attrs):
        try:
            yield
        finally:
            elapsed = max(0.0, time.monotonic() - started)
            record_compile_phase(phase_name, elapsed)
            emit(CompileStep(message=f"{phase_name}:done ({elapsed:.2f}s)"))


@contextmanager
def observe_workflow_phase(
    phase: str,
    *,
    workflow_name: str,
    run_id: str,
    turn_index: int = -1,
) -> Iterator[None]:
    """Wrap one workflow dispatch phase (coordinator choke point only)."""
    started = time.monotonic()
    logger.info(
        "workflow.phase.begin run_id=%s phase=%s workflow=%s turn=%s",
        run_id,
        phase,
        workflow_name,
        turn_index if turn_index >= 0 else "-",
    )
    if is_observability_enabled():
        emit(
            WorkflowPhaseBegin(
                run_id=run_id,
                workflow_name=workflow_name,
                phase=phase,
                turn_index=turn_index,
            )
        )
    phase_ok = True
    try:
        yield
    except BaseException:
        phase_ok = False
        raise
    finally:
        duration_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        logger.info(
            "workflow.phase.end run_id=%s phase=%s workflow=%s duration_ms=%.0f ok=%s turn=%s",
            run_id,
            phase,
            workflow_name,
            duration_ms,
            phase_ok,
            turn_index if turn_index >= 0 else "-",
        )
        if is_observability_enabled():
            emit(
                WorkflowPhaseEnd(
                    run_id=run_id,
                    workflow_name=workflow_name,
                    phase=phase,
                    ok=phase_ok,
                    duration_ms=duration_ms,
                    turn_index=turn_index,
                )
            )


def emit_run_guardrail_triggered(
    *,
    guardrail: str,
    agent_name: str = "",
    detail: str = "",
    run_id: str | None = None,
) -> None:
    """Emit ``run.guardrail.triggered`` when observability is enabled."""
    if not is_observability_enabled():
        return
    rid = correlation_run_id(workspace_run_id=run_id or "")
    emit(
        RunGuardrailTriggered(
            run_id=rid,
            guardrail=guardrail,
            agent_name=agent_name,
            detail=detail,
        )
    )


def ensure_stream_callbacks(
    callbacks: Sequence[BaseCallbackHandler],
    *,
    run_id: str = "",
    agent_name: str = "",
) -> list[BaseCallbackHandler]:
    """Append observability and Braintrust callbacks when enabled."""
    out = list(callbacks)
    effective_run_id = correlation_run_id(workspace_run_id=run_id)
    if is_observability_enabled():
        from abt.infra.observability.langchain_callbacks import ObservabilityCallback

        out.append(ObservabilityCallback(run_id=effective_run_id, agent_name=agent_name))
    from abt.infra.observability.braintrust_callbacks import get_braintrust_callback

    bt_handler = get_braintrust_callback()
    if bt_handler is not None:
        out.append(bt_handler)
    return out


def begin_agent_stream_observability(
    *,
    run_id: str,
    agent_name: str,
    agent_index: int = 0,
    total_agents: int = 0,
) -> None:
    """Emit :class:`~abt.contracts.events.AgentRunStarted` at stream entry."""
    if not is_observability_enabled():
        return
    effective_run_id = correlation_run_id(workspace_run_id=run_id)
    emit(
        AgentRunStarted(
            run_id=effective_run_id,
            agent_name=agent_name,
            index=agent_index,
            total=total_agents,
        )
    )


def finalize_agent_stream_observability(
    *,
    run_id: str,
    agent_name: str,
    started_at: float,
    ok: bool,
    input_tokens: int,
    output_tokens: int,
    error: str = "",
    agent_index: int = 0,
    total_agents: int = 0,
) -> None:
    """Record stream outcome after :func:`~abt.core.components.stream_processor.run_agent_stream`."""
    if not is_observability_enabled():
        return
    effective_run_id = correlation_run_id(workspace_run_id=run_id)
    elapsed = max(0.0, time.monotonic() - started_at)
    record_agent_stream(
        ok=ok,
        elapsed_seconds=elapsed,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )
    emit(
        TokenUsage(
            run_id=effective_run_id,
            agent_name=agent_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    )
    emit(
        AgentRunFinished(
            run_id=effective_run_id,
            agent_name=agent_name,
            ok=ok,
            elapsed_seconds=elapsed,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            error=error,
        )
    )


def record_mcp_cache_event(*, source: str, hit: bool) -> None:
    record_mcp_cache(source=source, hit=hit)


def record_mcp_load_event(*, source: str, elapsed_seconds: float, tool_count: int) -> None:
    record_mcp_load(source=source, elapsed_seconds=elapsed_seconds, tool_count=tool_count)


def run_compile_phase(phase_name: str, fn: Callable[[], T]) -> T:
    """Run *fn* inside :func:`observe_compile_phase`."""
    with observe_compile_phase(phase_name):
        return fn()
