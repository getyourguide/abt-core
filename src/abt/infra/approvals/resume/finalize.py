"""Batch decision finalisation for the resume phase.

Implements steps 3d-g of the resume contract for one HITL batch (every
:class:`~abt.infra.approvals.models.Approval` row sharing an
``interrupt_id`` — i.e. every tool call ``HumanInTheLoopMiddleware``
flagged from the same model turn):

* **d.** ``aget_state`` to verify a *live* interrupt before CAS.
* **e.** Atomic CAS ``pending -> resolved`` per member.
* **f.** A SINGLE ``Command(resume=HITLResponse(decisions=[...]))`` replays
  the graph for the WHOLE batch — LangChain's middleware paused the graph
  once per model turn, not once per tool call, so it must resume the same way.

This module is fully agnostic of adapters and checkpoint backends: it
operates through the :class:`~abt.infra.approvals.store.ApprovalStore`
protocol and a compiled LangGraph ``agent`` passed in by the orchestrator.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from abt.infra.approvals.gate import pending_batch_from_state
from abt.infra.approvals.tool_args import tool_args_hash
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.infra.approvals.models import Approval, ApprovalDecision
    from abt.infra.approvals.resource import ResolvedApprovalResource
    from abt.infra.approvals.resume.orchestrator import ResumePhaseResult

log = get_logger(__name__)


def _tool_args_mismatches(rows: list[Approval], state: Any, agent: Any) -> set[str]:
    """``tool_call_id`` of every row whose live args no longer match its stored ``tool_args_hash``.

    Rows are matched to the live requests by ``tool_call_id`` (recovered the same way the batch was posted),
    never by position: *rows* is not always the whole original batch. A hashed row with no live counterpart
    cannot be verified and is flagged, as are all hashed rows when a live interrupt's requests are missing or
    unreadable. With no live interrupt there is nothing to compare.
    """
    interrupts = getattr(state, "interrupts", None) or ()
    if not interrupts:
        return set()
    batch = None
    if isinstance(getattr(interrupts[0], "value", None), dict):
        try:
            batch = pending_batch_from_state(
                state, interrupt_on_names=getattr(agent, "_abt_interrupt_on_names", None) or frozenset()
            )
        except (KeyError, TypeError, AttributeError):  # a persisted interrupt with malformed requests
            batch = None
    if batch is None:  # interrupt is live but its requests cannot be read or correlated to tool calls
        return {row.tool_call_id for row in rows if row.tool_args_hash}
    live_args = {member.tool_call_id: member.tool_args for member in batch.members}
    return {
        row.tool_call_id
        for row in rows
        if row.tool_args_hash
        and (row.tool_call_id not in live_args or tool_args_hash(live_args[row.tool_call_id]) != row.tool_args_hash)
    }


async def _finalize_batch(
    *,
    rows: list[Approval],
    decisions: dict[str, ApprovalDecision],  # tool_call_id -> decision
    decided_by_map: dict[str, str],  # tool_call_id -> decided_by
    reasons: dict[str, str],  # tool_call_id -> human-readable reason
    agent: Any,
    store: Any,
    resolved_by_row: dict[str, ResolvedApprovalResource],  # missing entry = fail-closed row, no real resource
    adapter_by_row: dict[str, Any],
    checkpoint_configurable: dict[str, Any],
    resume_result: ResumePhaseResult,
) -> None:
    """Commit every row's decision and replay the graph once for the whole batch.

    Fail-closed on any ``aget_state`` exception — committing decisions
    against an unverified graph would silently resolve the rows without
    ever running their tools, and future dispatches could not re-fire the
    decision (CAS rejects ``pending -> resolved`` twice).
    """
    from langchain.agents.middleware.human_in_the_loop import (
        ApproveDecision,
        HITLResponse,
        RejectDecision,
    )
    from langgraph.types import Command

    from abt.infra.approvals.models import ApprovalDecision as _AD

    batch_id = rows[0].interrupt_id

    # check live interrupts BEFORE committing any decision.
    try:
        state = await agent.aget_state({"configurable": checkpoint_configurable})
    except Exception as exc:
        log.warning(
            "[approvals] interrupt_id=%r: aget_state failed (%s); leaving batch pending, retry next dispatch.",
            batch_id,
            exc,
        )
        resume_result.still_pending_count += len(rows)
        return

    if not state.next and not getattr(state, "interrupts", None):
        log.warning(
            "[approvals] interrupt_id=%r: graph has no live interrupts; marking batch orphaned.",
            batch_id,
        )
        for row in rows:
            await asyncio.to_thread(store.mark_orphaned, row.approval_id)
        resume_result.orphaned_count += len(rows)
        return

    # The args shown to the approver are bound to the row by ``tool_args_hash``; deny any member whose live
    # args no longer hash to it, so what runs is what was approved.
    for tool_call_id in _tool_args_mismatches(rows, state, agent):
        if decisions[tool_call_id] != _AD.approved:
            continue  # already denied: keep the human decider on record
        log.warning(
            "[approvals] interrupt_id=%r tool_call_id=%r: args changed since approval; denying.", batch_id, tool_call_id
        )
        # decided_by stays the human approver: the audit row and resolution banner keep who approved the
        # call that was then refused; the reason carries why.
        decisions[tool_call_id] = _AD.denied
        reasons[tool_call_id] = "tool_args_changed"

    # Atomic CAS per row: pending -> resolved. Two different reasons a CAS
    # can fail, needing two different responses:
    #
    # 1. The row was already moved to a terminal non-``resolved`` status
    #    (``expired``/``failed``/``cancelled``) by our OWN fail-closed logic
    #    upstream (config-drift's ``mark_expired``, handle-recovery's
    #    ``mark_failed`` — both run synchronously in
    #    ``resume.orchestrator._process_one_batch`` before this batch ever
    #    reaches here). That's not a race — it's the same dispatch claiming
    #    the row first via a different code path. Skip CAS/handlers for just
    #    that row and let the rest of the batch resume normally; the row's
    #    decision still gets folded into the graph resume below since
    #    ``lc_decisions`` iterates ALL of ``rows``, not just ``won_rows``.
    # 2. A genuinely concurrent dispatch already resolved it (rare — the
    #    thread lease serialises dispatches on this thread) — that IS unsafe
    #    to partially commit around, so the whole batch aborts.
    from abt.infra.approvals.models import ApprovalStatus

    _ALREADY_FAIL_CLOSED = frozenset({ApprovalStatus.expired, ApprovalStatus.failed, ApprovalStatus.cancelled})
    won_rows: list[Approval] = []
    for row in rows:
        decision = decisions[row.tool_call_id]
        decided_by = decided_by_map[row.tool_call_id]
        won = await asyncio.to_thread(store.update_decision, row.approval_id, decision, decided_by)
        if not won:
            current = await asyncio.to_thread(store.get, row.approval_id)
            if current is not None and current.status in _ALREADY_FAIL_CLOSED:
                log.info(
                    "[approvals] approval_id=%r already fail-closed (status=%s) ahead of CAS — "
                    "skipping handlers for this row, resuming the rest of the batch normally.",
                    row.approval_id,
                    current.status.value,
                )
                continue
            log.info(
                "[approvals] approval_id=%r CAS lost (already resolved elsewhere) — aborting batch", row.approval_id
            )
            return
        won_rows.append(row)

    for row in won_rows:
        decision = decisions[row.tool_call_id]
        decided_by = decided_by_map[row.tool_call_id]
        log.info("[approvals] approval_id=%r decision=%s decided_by=%r", row.approval_id, decision.value, decided_by)
        # ``resolved``/``adapter`` are absent for fail-closed rows that never
        # reached a real resource (resource-not-found, config drift) — skip the
        # provider-side mark_resolved in that case (there's no provider handle).
        resolved = resolved_by_row.get(row.approval_id)
        adapter = adapter_by_row.get(row.approval_id)
        if adapter is not None and resolved is not None:
            try:
                await adapter.mark_resolved(
                    row.handle or {},
                    decision,
                    decided_by,
                    config=resolved.config,
                    options=resolved.options,
                )
            except Exception as exc:
                log.warning("[approvals] approval_id=%r mark_resolved failed (non-fatal): %s", row.approval_id, exc)

    # Build the batch decisions in the SAME order the rows were originally
    # created (list_pending_for_thread orders by created_at; grouping by
    # interrupt_id preserves that order) — this is the order
    # HumanInTheLoopMiddleware expects HITLResponse.decisions back in.
    lc_decisions: list[Any] = []
    for row in rows:
        decision = decisions[row.tool_call_id]
        if decision == _AD.approved:
            lc_decisions.append(ApproveDecision(type="approve"))
        else:
            reason = reasons.get(row.tool_call_id) or f"decided by {decided_by_map[row.tool_call_id]}"
            lc_decisions.append(RejectDecision(type="reject", message=reason))

    _new_interrupt = False
    try:
        async for _ in agent.astream(
            Command(resume=HITLResponse(decisions=lc_decisions)),
            config={"configurable": checkpoint_configurable},
            stream_mode=["updates"],
        ):
            pass  # drain the stream; dispatch_run.py handles exposures separately
    except Exception as exc:
        # A new GraphInterrupt means the resumed graph hit another approval
        # batch (e.g. the agent called more confirmation-required tools on
        # its next turn). Stored in the checkpoint, processed next dispatch.
        try:
            from langgraph.errors import GraphInterrupt

            is_new_interrupt = isinstance(exc, GraphInterrupt)
        except ImportError:
            is_new_interrupt = False
        if not is_new_interrupt:
            log.error("[approvals] error resuming graph for interrupt_id=%r: %s", batch_id, exc)
            resume_result.errors.append(f"{batch_id}: graph resume error: {exc}")
            return
        _new_interrupt = True
        log.info(
            "[approvals] interrupt_id=%r: new interrupt during resume (next turn also requires approval).", batch_id
        )

    if not _new_interrupt:
        try:
            final_state = await agent.aget_state({"configurable": checkpoint_configurable})
            msgs = (getattr(final_state, "values", None) or {}).get("messages", [])
            _captured_text = ""
            for msg in reversed(msgs):
                content = getattr(msg, "content", "")
                tool_calls = getattr(msg, "tool_calls", None)
                if content and not tool_calls:
                    if isinstance(content, str):
                        _captured_text = content
                    elif isinstance(content, list):
                        _captured_text = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
                    break
            if _captured_text:
                resume_result.resumed_output_texts.append(_captured_text)
        except Exception as _e:
            log.debug("[approvals] could not capture final agent text after resume: %s", _e)

    resume_result.resumed_count += len(won_rows)
    # Every row in `rows` (not just `won_rows`) belongs to the same batch/turn
    # and therefore the same prompt_index — use the full list so a batch where
    # EVERY member was already fail-closed ahead of the CAS loop (won_rows
    # empty) still advances turn-skipping instead of raising on max([]).
    max_pi = max((row.prompt_index or 0) for row in rows)
    if resume_result.max_resumed_prompt_index is None or max_pi > resume_result.max_resumed_prompt_index:
        resume_result.max_resumed_prompt_index = max_pi


__all__: list[str] = []
