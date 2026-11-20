"""SQLite-backed approval store (default production backend)."""

from __future__ import annotations

from pathlib import Path

from abt.infra.approvals.store.sqlite_approvals_crud import SqliteApprovalCrudMixin
from abt.infra.approvals.store.sqlite_audit_queue import SqliteAuditQueueMixin
from abt.infra.approvals.store.sqlite_connection import SqliteConnectionMixin
from abt.infra.approvals.store.sqlite_thread_leases import SqliteThreadLeaseMixin


class SqliteApprovalStore(
    SqliteConnectionMixin,
    SqliteApprovalCrudMixin,
    SqliteThreadLeaseMixin,
    SqliteAuditQueueMixin,
):
    """SQLite-backed approval store (default production backend).

    *db_path* defaults to ``target/approvals/approvals.sqlite`` relative to
    the project root.  The directory is created on first write.

    Thread-safe: each call acquires the internal ``threading.Lock``; SQLite
    ``check_same_thread=False`` is used so async callers (via
    ``asyncio.to_thread``, see ``gate.py``/``resume/orchestrator.py``/
    ``resume/finalize.py``) can share the connection without blocking the
    event loop.
    """

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path)
