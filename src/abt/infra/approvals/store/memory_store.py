"""Thread-safe in-memory approval store for unit tests."""

from __future__ import annotations

import threading
from typing import Any

from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalStatus,
    PendingPrompt,
    UnauthorizedAttempt,
)
from abt.infra.approvals.store.helpers import now


class InMemoryApprovalStore:
    """Thread-safe in-memory store for unit tests.  Zero disk I/O."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._approvals: dict[str, Approval] = {}
        self._leases: dict[str, tuple[str, float]] = {}  # thread_id → (owner, expires_epoch)
        self._unauthorized: list[UnauthorizedAttempt] = []
        self._pending_prompts: list[PendingPrompt] = []

    def create(self, approval: Approval) -> None:
        with self._lock:
            self._approvals.setdefault(approval.approval_id, approval)

    def update_handle(self, approval_id: str, handle: dict) -> None:
        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing:
                self._approvals[approval_id] = existing.model_copy(update={"handle": handle})

    def update_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:

        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing is None or existing.status != ApprovalStatus.pending:
                return False
            self._approvals[approval_id] = existing.model_copy(
                update={
                    "status": ApprovalStatus.resolved,
                    "decision": decision,
                    "decided_by": decided_by,
                    "decided_at": now(),
                }
            )
            return True

    def record_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing is None or existing.status != ApprovalStatus.pending or existing.decision is not None:
                return False
            self._approvals[approval_id] = existing.model_copy(
                update={"decision": decision, "decided_by": decided_by, "decided_at": now()}
            )
            return True

    def mark_orphaned(self, approval_id: str) -> None:
        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing and existing.status == ApprovalStatus.pending:
                self._approvals[approval_id] = existing.model_copy(update={"status": ApprovalStatus.orphaned})

    def mark_failed(self, approval_id: str) -> None:
        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing and existing.status == ApprovalStatus.pending:
                self._approvals[approval_id] = existing.model_copy(update={"status": ApprovalStatus.failed})

    def mark_cancelled(self, approval_id: str) -> None:
        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing and existing.status in {
                ApprovalStatus.pending,
                ApprovalStatus.orphaned,
                ApprovalStatus.failed,
            }:
                self._approvals[approval_id] = existing.model_copy(update={"status": ApprovalStatus.cancelled})

    def mark_expired(self, approval_id: str) -> None:
        with self._lock:
            existing = self._approvals.get(approval_id)
            if existing and existing.status == ApprovalStatus.pending:
                self._approvals[approval_id] = existing.model_copy(update={"status": ApprovalStatus.expired})

    def get(self, approval_id: str) -> Approval | None:
        with self._lock:
            return self._approvals.get(approval_id)

    def list_pending_for_thread(self, thread_id: str) -> list[Approval]:
        with self._lock:
            return [
                a for a in self._approvals.values() if a.thread_id == thread_id and a.status == ApprovalStatus.pending
            ]

    def list_for_thread(self, thread_id: str) -> list[Approval]:
        with self._lock:
            return [a for a in self._approvals.values() if a.thread_id == thread_id]

    def list_all(self, limit: int = 200) -> list[Approval]:
        with self._lock:
            items = sorted(self._approvals.values(), key=lambda a: a.created_at, reverse=True)
            return items[:limit]

    def acquire_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        import time

        with self._lock:
            existing = self._leases.get(thread_id)
            now = time.time()
            if existing is not None:
                ex_owner, ex_expires = existing
                if ex_expires >= now and ex_owner != owner:
                    return False  # busy
            self._leases[thread_id] = (owner, now + ttl_seconds)
            return True

    def release_thread_lease(self, thread_id: str, owner: str) -> None:
        with self._lock:
            existing = self._leases.get(thread_id)
            if existing and existing[0] == owner:
                del self._leases[thread_id]

    def renew_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        import time

        with self._lock:
            existing = self._leases.get(thread_id)
            if existing and existing[0] == owner:
                self._leases[thread_id] = (owner, time.time() + ttl_seconds)
                return True
            return False

    # ------------------------------------------------------------------
    # Unauthorized-attempt audit log
    # ------------------------------------------------------------------

    def append_unauthorized_attempt(self, approval_id: str, identity: str, reason: str) -> None:
        with self._lock:
            self._unauthorized.append(
                UnauthorizedAttempt(
                    approval_id=approval_id,
                    identity=identity,
                    reason=reason,
                )
            )

    def list_unauthorized_attempts(self, approval_id: str) -> list[UnauthorizedAttempt]:
        with self._lock:
            return [a for a in self._unauthorized if a.approval_id == approval_id]

    # ------------------------------------------------------------------
    # Pending-prompts queue
    # ------------------------------------------------------------------

    def enqueue_pending_prompt(
        self,
        thread_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._pending_prompts.append(
                PendingPrompt(
                    thread_id=thread_id,
                    prompt=prompt,
                    metadata=dict(metadata or {}),
                )
            )

    def list_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        with self._lock:
            return [p for p in self._pending_prompts if p.thread_id == thread_id]

    def drain_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        with self._lock:
            drained = [p for p in self._pending_prompts if p.thread_id == thread_id]
            self._pending_prompts = [p for p in self._pending_prompts if p.thread_id != thread_id]
            return drained
