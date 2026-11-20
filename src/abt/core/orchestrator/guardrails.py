"""Guardrail summary helpers for agent runs."""

from __future__ import annotations

from abt.contracts.types import FrozenRunGuardrailSummary, RunGuardrailSummary
from abt.infra.observability.hooks import emit_run_guardrail_triggered
from abt.infra.run_identity import correlation_run_id
from abt.log import get_logger

logger = get_logger(__name__)


def frozen_guardrails(summary: RunGuardrailSummary | None) -> FrozenRunGuardrailSummary | None:
    if summary is None or summary.is_empty():
        return None
    return summary.freeze()


def report_guardrail_triggered(
    *,
    guardrail: str,
    agent_name: str = "",
    detail: str = "",
    run_id: str | None = None,
) -> None:
    """Log and emit a structured guardrail event (WARNING + EventBus)."""
    workspace_rid = (run_id or "").strip()
    rid = correlation_run_id(workspace_run_id=workspace_rid)
    msg = f"[GUARDRAIL] {guardrail}"
    if rid:
        msg = f"{msg} run_id={rid}"
    if workspace_rid and workspace_rid != rid:
        msg = f"{msg} workspace_run_id={workspace_rid}"
    if agent_name:
        msg = f"{msg} agent={agent_name!r}"
    if detail:
        msg = f"{msg} ({detail})"
    logger.warning(msg)
    emit_detail = detail
    if workspace_rid and workspace_rid != rid:
        ws_note = f"workspace_run_id={workspace_rid}"
        emit_detail = f"{emit_detail}; {ws_note}" if emit_detail else ws_note
    emit_run_guardrail_triggered(
        guardrail=guardrail,
        agent_name=agent_name,
        detail=emit_detail,
        run_id=rid or None,
    )


def log_guardrail_summary(
    agent_name: str,
    summary: RunGuardrailSummary | None,
    *,
    run_id: str | None = None,
) -> None:
    """Emit guardrail events for loop-detection telemetry (middleware warnings use ``run_warning``)."""
    if summary is None or not summary.loop_events:
        return
    for event in summary.loop_events:
        report_guardrail_triggered(
            guardrail=f"loop_detected_{event.level}",
            agent_name=agent_name,
            detail=f"detector={event.detector} tool={event.tool}",
            run_id=run_id,
        )
