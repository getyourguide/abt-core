"""Thread lease operations for the SQLite approval store."""

from __future__ import annotations

from datetime import UTC, datetime

from abt.infra.approvals.store.helpers import iso


class SqliteThreadLeaseMixin:
    """Thread-lease table operations."""

    def acquire_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        """Acquire an exclusive lease for *thread_id*.

        Atomic via INSERT … ON CONFLICT … WHERE expires_at < now.
        Returns True if acquired, False if busy (another owner holds a live lease).
        """
        import time

        now_ts = time.time()
        expires_ts = now_ts + ttl_seconds
        expires_iso = iso(datetime.fromtimestamp(expires_ts, tz=UTC))
        now_iso = iso(datetime.fromtimestamp(now_ts, tz=UTC))

        with self._cursor() as cur:
            # Single atomic statement: insert a fresh row, or — on conflict —
            # take over the lease when either the previous lease has expired
            # OR the requester already owns it (renewing ``expires_at`` in that
            # case, matching ``InMemoryApprovalStore`` semantics; Q1).
            cur.execute(
                """
                INSERT INTO thread_leases (thread_id, owner, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE
                    SET owner=excluded.owner, expires_at=excluded.expires_at
                    WHERE thread_leases.expires_at < ?
                       OR thread_leases.owner = excluded.owner
                """,
                (thread_id, owner, expires_iso, now_iso),
            )
            # rowcount==1 means we won the upsert; otherwise another live owner holds it.
            return cur.rowcount == 1

    def release_thread_lease(self, thread_id: str, owner: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM thread_leases WHERE thread_id=? AND owner=?",
                (thread_id, owner),
            )

    def renew_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        import time

        expires_iso = iso(datetime.fromtimestamp(time.time() + ttl_seconds, tz=UTC))
        with self._cursor() as cur:
            cur.execute(
                "UPDATE thread_leases SET expires_at=? WHERE thread_id=? AND owner=?",
                (expires_iso, thread_id, owner),
            )
            return cur.rowcount == 1
