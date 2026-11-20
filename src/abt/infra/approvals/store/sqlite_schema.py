"""SQLite DDL for the default approval store backend."""

from __future__ import annotations

SQLITE_APPROVAL_STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    approval_id          TEXT PRIMARY KEY,
    thread_id            TEXT NOT NULL,
    workflow_name        TEXT NOT NULL,
    interrupt_id         TEXT NOT NULL DEFAULT '',
    tool_call_id         TEXT NOT NULL DEFAULT '',
    tool_name            TEXT NOT NULL,
    tool_args_hash       TEXT NOT NULL DEFAULT '',
    resource_name        TEXT NOT NULL DEFAULT '',
    resource_type        TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'pending',
    handle_json          TEXT,
    config_nonsecret_json TEXT NOT NULL DEFAULT '{}',
    config_hash          TEXT NOT NULL DEFAULT '',
    prompt_index         INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    decided_at           TEXT,
    decided_by           TEXT,
    decision             TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_thread_status
    ON approvals (thread_id, status);

CREATE INDEX IF NOT EXISTS idx_approvals_interrupt
    ON approvals (interrupt_id);

CREATE TABLE IF NOT EXISTS thread_leases (
    thread_id   TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

-- Unauthorized-attempt audit log.  An append-only forensic trail that
-- survives row termination and process restart.  No unique constraint —
-- the same identity may retry repeatedly and every attempt is recorded.
CREATE TABLE IF NOT EXISTS approval_unauthorized_attempts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    approval_id   TEXT NOT NULL,
    identity      TEXT NOT NULL,
    reason        TEXT NOT NULL,
    attempted_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_unauth_attempts_approval
    ON approval_unauthorized_attempts (approval_id, attempted_at);

-- Pending-prompts queue — user prompts that arrived while an approval
-- was still pending for this thread.  Drained by the operator (or a
-- webhook/orchestrator) once the approval resolves so no input is lost.
CREATE TABLE IF NOT EXISTS approval_pending_prompts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id      TEXT NOT NULL,
    prompt         TEXT NOT NULL,
    metadata_json  TEXT NOT NULL DEFAULT '{}',
    enqueued_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_prompts_thread
    ON approval_pending_prompts (thread_id, enqueued_at);
"""
