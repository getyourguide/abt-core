"""``abt approvals``: read and decide external-approval requests in the project's approval store."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from abt.exceptions import AbtError
from abt.infra.approvals.models import ApprovalDecision, ApprovalStatus

if TYPE_CHECKING:
    from abt.infra.approvals.models import Approval

#: ``abt approvals list`` reads at most this many rows.
_LIST_LIMIT = 500


def _store(root: Path):
    from abt.infra.approvals.store import get_approval_store

    return get_approval_store(root)


def _get(store, approval_id: str) -> Approval:
    row = store.get(approval_id)
    if row is None:
        raise AbtError(f"Approval {approval_id!r} not found.", code="E_NOT_FOUND", exit_code=1)
    return row


def list_approvals(
    root: Path, *, thread_id: str | None = None, agent: str | None = None, status: str | None = None
) -> list[Approval]:
    store = _store(root)
    # The thread path is a keyed lookup: ``list_all`` would scan every approval just to filter on one thread.
    fetched = store.list_for_thread(thread_id) if thread_id else store.list_all(limit=_LIST_LIMIT)
    # Display order and the row cap are defined here, not by whichever order a store happens to return.
    rows = sorted(fetched, key=lambda r: r.created_at, reverse=True)[:_LIST_LIMIT]
    wanted = status.strip().lower() if status else None
    return [r for r in rows if (not agent or r.workflow_name == agent) and (not wanted or r.status.value == wanted)]


def get_approval(root: Path, approval_id: str) -> Approval:
    return _get(_store(root), approval_id)


@dataclass(frozen=True)
class PollOutcome:
    #: ``not_pending``: already decided/cancelled; ``no_handle``: the provider post failed, nothing to poll.
    state: Literal["not_pending", "no_handle", "pending", "decided"]
    approval: Approval
    approved: bool = False
    decided_by: str | None = None


async def poll_approval(root: Path, approval_id: str, *, target: str | None, profiles_dir: str | None) -> PollOutcome:
    """One ``fetch_decision`` cycle against the provider. Does not resume the run (``abt dispatch`` does).

    Reads the resource from the compiled ``target/manifest.json`` and activates the project's profile
    first: the provider's config (e.g. Slack's ``bot_token``) is read from it.
    """
    from abt.artifacts import load_manifest
    from abt.commands.compile import workspace_manifest_path
    from abt.infra.approvals.resource import resolve_approval_resource_by_name
    from abt.project import ProjectContext
    from abt.runtime_context import safe_activate_project

    row = _get(_store(root), approval_id)
    if row.status != ApprovalStatus.pending:
        return PollOutcome("not_pending", row)
    ctx = ProjectContext.from_root(root)
    # The compiled ``approvals:`` block, like every other runtime reader (never a fresh abt.yaml parse).
    manifest_path = workspace_manifest_path(ctx)
    if not manifest_path.is_file():
        raise AbtError(
            f"No compiled manifest at {manifest_path}; run `abt compile` first.", code="E_MANIFEST_MISSING", exit_code=1
        )
    project_config = load_manifest(manifest_path).project_config
    safe_activate_project(
        root,
        profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
        target=target,
        project_config=project_config,
    )
    try:
        resolved = resolve_approval_resource_by_name(
            row.resource_name, project_approvals=project_config.approvals or {}, providers_dir=ctx.providers_dir
        )
    except Exception as exc:
        raise AbtError(f"Could not resolve resource {row.resource_name!r}: {exc}", exit_code=1) from exc
    if not row.handle:
        return PollOutcome("no_handle", row)
    result = await resolved.adapter_cls().poll(
        row.handle,
        approval_id,
        config=resolved.config,
        options=resolved.options,
        allowed=resolved.allowed_approvers,
    )
    if result.status == "decided":
        return PollOutcome("decided", row, approved=bool(result.approved), decided_by=result.decided_by)
    return PollOutcome("pending", row)


@dataclass(frozen=True)
class ResumeOutcome:
    #: The row before the decision; when already resolved, nothing was written.
    approval: Approval
    already_resolved: bool
    decision: ApprovalDecision
    #: False when another writer resolved the row first (compare-and-set lost).
    won: bool


def decide_approval(root: Path, approval_id: str, *, approve: bool, by: str) -> ResumeOutcome:
    """Force a decision (the recovery path for orphaned approvals); idempotent on resolved rows."""
    store = _store(root)
    # ``record_decision`` joined the protocol after third-party stores existed. Checking here, its only caller,
    # keeps dispatch, ``list`` and ``show`` working for a store that predates it.
    if not callable(getattr(store, "record_decision", None)):
        raise AbtError(
            f"Approval store {type(store).__name__!r} does not implement "
            "record_decision(approval_id, decision, decided_by) -> bool, which `abt approvals resume` needs.",
            code="E_APPROVAL_STORE_UNSUPPORTED",
            hint="Add the method (see the ApprovalStore protocol in abt.infra.approvals.store).",
            exit_code=1,
        )
    row = _get(store, approval_id)
    decision = ApprovalDecision.approved if approve else ApprovalDecision.denied
    if row.status == ApprovalStatus.resolved or row.decision is not None:
        return ResumeOutcome(row, already_resolved=True, decision=decision, won=False)
    # Not resolved here: only the next dispatch's resume phase can answer the paused graph, and it only
    # looks at pending rows — resolving the row now would leave the interrupt unanswered.
    return ResumeOutcome(
        row, already_resolved=False, decision=decision, won=store.record_decision(approval_id, decision, by)
    )


def cancel_approvals(root: Path, *, approval_id: str | None = None, thread_id: str | None = None) -> list[str]:
    """Mark *approval_id* (or every pending approval of *thread_id*) cancelled; returns the ids cancelled."""
    store = _store(root)
    if approval_id:
        ids = [approval_id]
    elif thread_id:
        ids = [r.approval_id for r in store.list_pending_for_thread(thread_id)]
    else:
        raise AbtError("Provide --thread-id or an APPROVAL_ID.", code="E_CLI_USAGE", exit_code=1)
    for aid in ids:
        store.mark_cancelled(aid)
    return ids


__all__ = [
    "PollOutcome",
    "ResumeOutcome",
    "cancel_approvals",
    "decide_approval",
    "get_approval",
    "list_approvals",
    "poll_approval",
]
