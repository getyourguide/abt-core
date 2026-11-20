"""Resume-phase orchestrator — steps 1-2, per-batch dispatch, step 7.

This is the public surface of the resume phase.  It:

1. Acquires the thread lease and refuses the dispatch when a
   concurrent dispatch already holds it.
2. Lists pending approvals, groups them by ``interrupt_id`` (every row
   raised together in one ``HumanInTheLoopMiddleware`` interrupt — one model
   turn can flag several tool calls at once), and delegates each GROUP to
   :func:`_process_one_batch`, which wires the drift / timeout / poll steps
   to :func:`~abt.infra.approvals.resume.finalize._finalize_batch`.
7. Releases the lease in ``finally``, even when the batch loop raises.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from abt.infra.approvals.resume.drift import (
    check_config_drift,
    compute_age_seconds,
    get_approval_timeout_action,
    get_batch_wait_timeout,
    get_handle_recovery_seconds,
)
from abt.infra.approvals.resume.finalize import _finalize_batch
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.infra.approvals.models import Approval
    from abt.infra.approvals.resource import ResolvedApprovalResource
    from abt.infra.approvals.store import ApprovalStore

log = get_logger(__name__)


#: Keeps background unauthorized-attempt-logging tasks alive until completion
_BG_UNAUTHORIZED_TASKS: set[asyncio.Task[None]] = set()


def _lease_renew_interval(ttl_seconds: int) -> float:
    """Renew well before expiry so one slow store round-trip can't let the lease lapse."""
    return max(1.0, ttl_seconds / 3)


async def _keep_lease_alive(store: ApprovalStore, thread_id: str, owner: str, ttl_seconds: int) -> None:
    """Renew the thread lease until cancelled — the resumed agent turn can outlast its TTL."""
    while True:
        await asyncio.sleep(_lease_renew_interval(ttl_seconds))
        try:
            renewed = await asyncio.to_thread(store.renew_thread_lease, thread_id, owner, ttl_seconds=ttl_seconds)
        except Exception:
            log.warning("[approvals] thread_id=%r: lease renewal failed; retrying.", thread_id, exc_info=True)
            continue
        if not renewed:
            log.warning(
                "[approvals] thread_id=%r: lease no longer held by %r — a concurrent dispatch may resume it.",
                thread_id,
                owner,
            )
            return


class ResumeOutcome(enum.StrEnum):
    NOTHING_PENDING = "nothing_pending"
    RESUMED = "resumed"
    SKIPPED_LEASE_BUSY = "skipped_lease_busy"
    STILL_PENDING = "still_pending"


@dataclass
class ResumePhaseResult:
    outcome: ResumeOutcome
    resumed_count: int = 0
    still_pending_count: int = 0
    orphaned_count: int = 0
    errors: list[str] = field(default_factory=list)
    #: Highest ``prompt_index`` among resumed approvals — ``None`` when nothing resumed.
    #: ``dispatch_run.py`` uses this to skip already-completed turns.
    max_resumed_prompt_index: int | None = None
    #: Final AI-message text captured after each batch ``astream(Command(resume=...))``
    #: completes.  One entry per resumed BATCH (in order).  ``dispatch_run.py`` uses
    #: the last entry to dispatch exposures when the resume phase ran all turns.
    resumed_output_texts: list[str] = field(default_factory=list)


async def run_resume_phase(
    *,
    thread_id: str,
    agent: Any,  # compiled LangGraph agent (with checkpointer)
    store: ApprovalStore,
    resource_by_name: dict[str, ResolvedApprovalResource],
    checkpoint_configurable: dict[str, Any],  # e.g. {"thread_id": ...} for aget_state
    manifest: Any,  # WritableManifest — for approval timeout policy
    dispatch_id: str | None = None,
    lease_ttl_seconds: int = 300,
) -> ResumePhaseResult:
    """Execute the full resume phase for *thread_id*.

    Returns immediately with ``SKIPPED_LEASE_BUSY`` if another dispatch
    holds the thread lease.  Otherwise acquires the lease, processes every
    pending batch, and releases the lease in a ``finally`` block.
    """
    owner = dispatch_id or uuid.uuid4().hex

    # Step 1 — atomic lease acquire.
    acquired = await asyncio.to_thread(store.acquire_thread_lease, thread_id, owner, ttl_seconds=lease_ttl_seconds)
    if not acquired:
        log.info(
            "[approvals] thread_id=%r lease busy — another dispatch is in progress; skipping resume.",
            thread_id,
        )
        return ResumePhaseResult(outcome=ResumeOutcome.SKIPPED_LEASE_BUSY)

    result = ResumePhaseResult(outcome=ResumeOutcome.NOTHING_PENDING)
    renewer = asyncio.create_task(_keep_lease_alive(store, thread_id, owner, lease_ttl_seconds))
    try:
        # Step 2 — list pending rows for this thread, grouped into batches.
        pending = await asyncio.to_thread(store.list_pending_for_thread, thread_id)
        if not pending:
            return result

        result.outcome = ResumeOutcome.STILL_PENDING
        # Fall back to approval_id when interrupt_id is empty (pre-migration
        # rows predate this field) so unrelated rows don't coalesce into one
        # bogus batch under the shared key "".
        batches: dict[str, list[Approval]] = {}
        for row in pending:
            batches.setdefault(row.interrupt_id or row.approval_id, []).append(row)

        # Step 3 — per-batch dispatch.
        for rows in batches.values():
            await _process_one_batch(
                rows=rows,
                agent=agent,
                store=store,
                resource_by_name=resource_by_name,
                checkpoint_configurable=checkpoint_configurable,
                manifest=manifest,
                resume_result=result,
            )

        if result.resumed_count > 0:
            result.outcome = ResumeOutcome.RESUMED
        elif result.still_pending_count == 0 and result.orphaned_count > 0:
            result.outcome = ResumeOutcome.NOTHING_PENDING

        return result

    finally:
        # Step 7 — stop renewing, then release lease unconditionally.
        renewer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewer
        await asyncio.to_thread(store.release_thread_lease, thread_id, owner)


async def _append_unauthorized_attempt_bg(store: Any, apid: str, who: str, reason: str) -> None:
    """Background write of an unauthorized-attempt audit row (non-blocking)."""
    try:
        await asyncio.to_thread(store.append_unauthorized_attempt, apid, who, reason)
    except Exception as exc:
        log.error(
            "[approvals] approval_id=%r: UnauthorizedAttemptLog.append failed on %s backend (%s); "
            "continuing with log-only.",
            apid,
            type(store).__name__,
            exc,
        )


def _on_unauthorized_factory(store: Any) -> Any:
    def _on_unauthorized(apid: str, who: str, reason: str) -> None:
        # persist the attempt to the store so the audit trail survives
        # row termination and process restart.  Logging alone was
        # forensically weak — there was no way to reconstruct "who tried to
        # approve what" after the row resolved or the log file rotated.
        from abt.infra.approvals.store import UnauthorizedAttemptLog

        if isinstance(store, UnauthorizedAttemptLog):
            # This callback is a sync ``Callable[[str, str, str], None]`` per
            # the adapter contract (external_approval.py), so the store write
            # can't be awaited here directly — schedule it as a tracked
            # background task instead of blocking the event loop.
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(_append_unauthorized_attempt_bg(store, apid, who, reason))
                _BG_UNAUTHORIZED_TASKS.add(task)
                task.add_done_callback(_BG_UNAUTHORIZED_TASKS.discard)
            except RuntimeError as exc:
                log.error(
                    "[approvals] approval_id=%r: could not schedule UnauthorizedAttemptLog.append "
                    "(no running loop: %s); continuing with log-only.",
                    apid,
                    exc,
                )
        else:
            log.info(
                "[approvals] store backend %s does not implement "
                "UnauthorizedAttemptLog — unauthorized attempt logged but NOT "
                "persisted.  Register a backend that supports the "
                "protocol for a durable audit trail.",
                type(store).__name__,
            )
        log.warning("[approvals] approval_id=%r unauthorized attempt by %r (%s)", apid, who, reason)

    return _on_unauthorized


async def _process_one_batch(
    *,
    rows: list[Approval],
    agent: Any,
    store: Any,
    resource_by_name: dict[str, ResolvedApprovalResource],
    checkpoint_configurable: dict[str, Any],
    manifest: Any,
    resume_result: ResumePhaseResult,
) -> None:
    """Poll every still-pending member of one HITL batch; finalize once all are terminal."""
    from abt.infra.approvals.models import OWN_IDENTITY_UNRESOLVED, ApprovalDecision

    # A single `interrupt()` call raised the whole batch, so a single
    # `Command(resume=...)` must answer for every member — there's no such
    # thing as "resolve 3 of 4 and leave the 4th pending" the way the old
    # per-row model allowed. Rows that can't be normally decided (missing
    # resource, config drift, unrecoverable missing handle) still need a
    # terminal decision — fail-closed deny — so one broken member can't wedge
    # its healthy batch-mates forever.
    decisions: dict[str, ApprovalDecision] = {}
    decided_by_map: dict[str, str] = {}
    reasons: dict[str, str] = {}
    resolved_by_row: dict[str, ResolvedApprovalResource] = {}
    adapter_by_row: dict[str, Any] = {}
    on_unauthorized = _on_unauthorized_factory(store)
    identity_unresolved: set[str] = set()  # tool_call_ids whose last poll skipped a decision for lack of own identity

    def _fail_closed(row: Approval, *, reason: str) -> None:
        decisions[row.tool_call_id] = ApprovalDecision.denied
        decided_by_map[row.tool_call_id] = "abt://system"
        reasons[row.tool_call_id] = reason

    for row in rows:
        approval_id = row.approval_id

        resolved = resource_by_name.get(row.resource_name)
        if resolved is None:
            log.warning(
                "[approvals] approval_id=%r resource %r not found; denying (fail-closed).",
                approval_id,
                row.resource_name,
            )
            resume_result.errors.append(f"{approval_id}: resource {row.resource_name!r} not found")
            _fail_closed(row, reason="approval_resource_not_found")
            continue

        if await check_config_drift(row=row, resolved=resolved, store=store):
            resume_result.errors.append(f"{approval_id}: config drift — row expired")
            _fail_closed(row, reason="config_drift")
            continue

        adapter = resolved.adapter_cls()
        resolved_by_row[approval_id] = resolved
        adapter_by_row[approval_id] = adapter

        if row.decision is not None:
            # Forced via ``abt approvals resume``: the provider is not consulted (it may be unreachable or
            # the handle lost — that is why an operator forced it).
            decisions[row.tool_call_id] = row.decision
            decided_by_map[row.tool_call_id] = row.decided_by or "abt://cli"
            continue

        if row.handle is None:
            # a pending row whose handle was never written means the creator
            # crashed between ``store.create()`` and ``store.update_handle()``.
            # After the recovery window, mark it failed so the thread can proceed.
            age = compute_age_seconds(row)
            recovery = get_handle_recovery_seconds()
            if age > recovery:
                log.warning(
                    "[approvals] approval_id=%r pending with handle=None for %.0fs (> %.0fs "
                    "recovery window) — denying so the thread can proceed.",
                    approval_id,
                    age,
                    recovery,
                )
                try:
                    await asyncio.to_thread(store.mark_failed, approval_id)
                except Exception as exc:
                    log.error(
                        "[approvals] approval_id=%r mark_failed raised during handle recovery: %s", approval_id, exc
                    )
                resume_result.errors.append(
                    f"{approval_id}: pending with handle=None for {age:.0f}s (>{recovery:.0f}s); denied"
                )
                _fail_closed(row, reason="approval_infra_failed:missing_handle")
            else:
                log.warning(
                    "[approvals] approval_id=%r has no handle (post failed, age=%.0fs); "
                    "skipping poll until recovery window (%.0fs) elapses.",
                    approval_id,
                    age,
                    recovery,
                )
                resume_result.still_pending_count += 1
            continue

        try:
            poll_result = await adapter.poll(
                row.handle,
                approval_id,
                config=resolved.config,
                options=resolved.options,
                allowed=resolved.allowed_approvers,
                on_unauthorized=on_unauthorized,
            )
        except Exception as exc:
            log.warning("[approvals] poll raised for approval_id=%r: %s — retrying next dispatch", approval_id, exc)
            resume_result.still_pending_count += 1
            continue

        if poll_result.status != "decided":
            if poll_result.reason == OWN_IDENTITY_UNRESOLVED:
                identity_unresolved.add(row.tool_call_id)
                resume_result.errors.append(
                    f"{approval_id}: a decision was skipped because the approval adapter's own identity could not "
                    "be resolved; it will be retried on the next dispatch"
                )
            resume_result.still_pending_count += 1
            continue

        decisions[row.tool_call_id] = ApprovalDecision.approved if poll_result.approved else ApprovalDecision.denied
        decided_by_map[row.tool_call_id] = poll_result.decided_by

    # Members with a real decision above are terminal. Everything else in
    # `rows` is still genuinely pending — apply the shared batch timeout (the
    # MIN of every member's finite configured approval_timeout) before giving
    # up on this dispatch: each still-pending member honours its OWN
    # on_approval_timeout action, only the clock is shared.
    still_pending_rows = [r for r in rows if r.tool_call_id not in decisions]
    if still_pending_rows:
        batch_timeout = get_batch_wait_timeout(rows, manifest)
        if batch_timeout is not None and max(compute_age_seconds(r) for r in rows) > batch_timeout:
            for row in still_pending_rows:
                action = get_approval_timeout_action(row, manifest)
                if row.tool_call_id in identity_unresolved:
                    action = "deny"  # an outage must never turn into an approval on timeout
                decisions[row.tool_call_id] = (
                    ApprovalDecision.approved if action == "approve" else ApprovalDecision.denied
                )
                decided_by_map[row.tool_call_id] = "abt://timeout"
                reasons[row.tool_call_id] = "timeout"
                resume_result.still_pending_count -= 1  # was counted pending above; now terminal via timeout
                log.info(
                    "[approvals] approval_id=%r timed out as part of batch (batch_timeout=%.0fs)",
                    row.approval_id,
                    batch_timeout,
                )

    if not all(row.tool_call_id in decisions for row in rows):
        return  # at least one member is still genuinely pending — try again next dispatch

    await _finalize_batch(
        rows=rows,
        decisions=decisions,
        decided_by_map=decided_by_map,
        reasons=reasons,
        agent=agent,
        store=store,
        resolved_by_row=resolved_by_row,
        adapter_by_row=adapter_by_row,
        checkpoint_configurable=checkpoint_configurable,
        resume_result=resume_result,
    )


__all__ = [
    "ResumeOutcome",
    "ResumePhaseResult",
    "run_resume_phase",
]
