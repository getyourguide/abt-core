"""Unauthorized-attempt audit log and pending-prompt queue for SQLite store."""

from __future__ import annotations

import json
from typing import Any

from abt.infra.approvals.models import PendingPrompt, UnauthorizedAttempt
from abt.infra.approvals.store.helpers import iso, now, parse_dt


class SqliteAuditQueueMixin:
    """Unauthorized-attempt audit log and pending-prompt queue."""

    def append_unauthorized_attempt(self, approval_id: str, identity: str, reason: str) -> None:
        """Append one audit record.  Append-only — never updated."""
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO approval_unauthorized_attempts
                    (approval_id, identity, reason, attempted_at)
                VALUES (?, ?, ?, ?)
                """,
                (approval_id, identity, reason, iso(now())),
            )

    def list_unauthorized_attempts(self, approval_id: str) -> list[UnauthorizedAttempt]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT approval_id, identity, reason, attempted_at
                FROM approval_unauthorized_attempts
                WHERE approval_id = ?
                ORDER BY attempted_at
                """,
                (approval_id,),
            )
            rows = cur.fetchall()
        return [
            UnauthorizedAttempt(
                approval_id=r["approval_id"],
                identity=r["identity"],
                reason=r["reason"],
                attempted_at=parse_dt(r["attempted_at"]) or now(),
            )
            for r in rows
        ]

    def enqueue_pending_prompt(
        self,
        thread_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO approval_pending_prompts
                    (thread_id, prompt, metadata_json, enqueued_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    thread_id,
                    prompt,
                    json.dumps(metadata or {}, sort_keys=True, default=str),
                    iso(now()),
                ),
            )

    def list_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT thread_id, prompt, metadata_json, enqueued_at
                FROM approval_pending_prompts
                WHERE thread_id = ?
                ORDER BY enqueued_at
                """,
                (thread_id,),
            )
            rows = cur.fetchall()
        return [
            PendingPrompt(
                thread_id=r["thread_id"],
                prompt=r["prompt"],
                metadata=json.loads(r["metadata_json"] or "{}"),
                enqueued_at=parse_dt(r["enqueued_at"]) or now(),
            )
            for r in rows
        ]

    def drain_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        """Return and delete all queued prompts for *thread_id*, atomically."""
        # No RETURNING on DELETE before SQLite 3.35, which older distributions still ship. sqlite3 only opens a
        # transaction at the first write, so a plain SELECT then DELETE leaves a gap in which a prompt enqueued
        # by another connection is deleted unread. BEGIN IMMEDIATE takes the write lock before the SELECT,
        # which also stops two drainers from returning the same prompt.
        with self._cursor() as cur:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                """
                SELECT thread_id, prompt, metadata_json, enqueued_at
                FROM approval_pending_prompts
                WHERE thread_id = ?
                ORDER BY enqueued_at
                """,
                (thread_id,),
            )
            rows = cur.fetchall()
            cur.execute(
                "DELETE FROM approval_pending_prompts WHERE thread_id = ?",
                (thread_id,),
            )
        return [
            PendingPrompt(
                thread_id=r["thread_id"],
                prompt=r["prompt"],
                metadata=json.loads(r["metadata_json"] or "{}"),
                enqueued_at=parse_dt(r["enqueued_at"]) or now(),
            )
            for r in rows
        ]
