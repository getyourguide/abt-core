"""Approval row CRUD for the SQLite approval store."""

from __future__ import annotations

import json

from abt.infra.approvals.models import Approval, ApprovalDecision, ApprovalStatus
from abt.infra.approvals.store.helpers import iso, now, row_to_approval


class SqliteApprovalCrudMixin:
    """Approval CRUD backed by the ``approvals`` table."""

    def create(self, approval: Approval) -> None:
        """Insert a new pending approval row.  No-op if approval_id already exists."""
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT OR IGNORE INTO approvals (
                    approval_id, thread_id, workflow_name, interrupt_id, tool_call_id, tool_name,
                    tool_args_hash, resource_name, resource_type,
                    status, handle_json, config_nonsecret_json, config_hash,
                    prompt_index, created_at, decided_at, decided_by, decision
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    approval.approval_id,
                    approval.thread_id,
                    approval.workflow_name,
                    approval.interrupt_id,
                    approval.tool_call_id,
                    approval.tool_name,
                    approval.tool_args_hash,
                    approval.resource_name,
                    approval.resource_type,
                    approval.status.value,
                    json.dumps(approval.handle) if approval.handle is not None else None,
                    approval.config_nonsecret_json,
                    approval.config_hash,
                    approval.prompt_index,
                    iso(approval.created_at),
                    iso(approval.decided_at),
                    approval.decided_by,
                    approval.decision.value if approval.decision else None,
                ),
            )

    def update_handle(self, approval_id: str, handle: dict) -> None:
        """Persist the provider handle after the external artifact is created."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE approvals SET handle_json=? WHERE approval_id=?",
                (json.dumps(handle), approval_id),
            )

    def update_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        """Atomic CAS: flip pending → resolved.  Returns True iff this call won the race."""
        decided_now = iso(now())
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE approvals
                SET status=?, decision=?, decided_by=?, decided_at=?
                WHERE approval_id=? AND status=?
                """,
                (
                    ApprovalStatus.resolved.value,
                    decision.value,
                    decided_by,
                    decided_now,
                    approval_id,
                    ApprovalStatus.pending.value,
                ),
            )
            return cur.rowcount == 1

    def record_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        """Set the decision on a pending row, leaving it pending for the next resume phase."""
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE approvals
                SET decision=?, decided_by=?, decided_at=?
                WHERE approval_id=? AND status=? AND decision IS NULL
                """,
                (decision.value, decided_by, iso(now()), approval_id, ApprovalStatus.pending.value),
            )
            return cur.rowcount == 1

    def mark_orphaned(self, approval_id: str) -> None:
        """Mark the approval as orphaned (no live interrupt in graph state)."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE approvals SET status=? WHERE approval_id=? AND status=?",
                (ApprovalStatus.orphaned.value, approval_id, ApprovalStatus.pending.value),
            )

    def mark_failed(self, approval_id: str) -> None:
        """Mark the approval as failed: provider ``post()`` raised, the approval
        never reached the external service.

        Moves ``pending`` rows to ``failed`` so a subsequent dispatch on the
        same thread is not blocked by
        :meth:`list_pending_for_thread`, while still preserving the row as a
        durable audit record that an attempt was made.
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE approvals SET status=? WHERE approval_id=? AND status=?",
                (ApprovalStatus.failed.value, approval_id, ApprovalStatus.pending.value),
            )

    def mark_cancelled(self, approval_id: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE approvals SET status=? WHERE approval_id=? AND status IN (?,?,?)",
                (
                    ApprovalStatus.cancelled.value,
                    approval_id,
                    ApprovalStatus.pending.value,
                    ApprovalStatus.orphaned.value,
                    ApprovalStatus.failed.value,
                ),
            )

    def mark_expired(self, approval_id: str) -> None:
        """Mark expired due to config hash drift."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE approvals SET status=? WHERE approval_id=? AND status=?",
                (ApprovalStatus.expired.value, approval_id, ApprovalStatus.pending.value),
            )

    def get(self, approval_id: str) -> Approval | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
            row = cur.fetchone()
        return row_to_approval(dict(row)) if row else None

    def list_pending_for_thread(self, thread_id: str) -> list[Approval]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM approvals WHERE thread_id=? AND status=? ORDER BY created_at",
                (thread_id, ApprovalStatus.pending.value),
            )
            rows = cur.fetchall()
        return [row_to_approval(dict(r)) for r in rows]

    def list_for_thread(self, thread_id: str) -> list[Approval]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM approvals WHERE thread_id=? ORDER BY created_at",
                (thread_id,),
            )
            rows = cur.fetchall()
        return [row_to_approval(dict(r)) for r in rows]

    def list_all(self, limit: int = 200) -> list[Approval]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
            rows = cur.fetchall()
        return [row_to_approval(dict(r)) for r in rows]
