"""Approval store structural protocols (mandatory + optional capabilities)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    PendingPrompt,
    UnauthorizedAttempt,
)


@runtime_checkable
class ApprovalStore(Protocol):
    """Structural contract every approval store must satisfy.

    Replaces the previous ``SqliteApprovalStore | InMemoryApprovalStore``
    union alias — a real :class:`typing.Protocol` means:

    - adding a third backend (e.g. Postgres, or a custom test double)
      only needs to implement these methods; no type-alias edit ripples.
    - type-checkers flag implementations that drift from the contract.
    - structural typing means existing concrete classes keep working
      with zero inheritance changes.

    All implementations are synchronous (callers that are async execute
    from non-event-loop threads or accept the brief mutex as negligible).
    """

    def create(self, approval: Approval) -> None: ...

    def update_handle(self, approval_id: str, handle: dict) -> None: ...

    def update_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        """Atomic CAS: pending → resolved. Returns True if this call won the race."""
        ...

    def record_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        """Record an operator's decision on a still-pending row without resolving it.

        The row must stay ``pending`` so the next dispatch's resume phase finds it and
        replays the decision into the paused graph (``update_decision`` then resolves it).
        Returns True iff the row was pending with no decision recorded yet.
        """
        ...

    def mark_orphaned(self, approval_id: str) -> None:
        """Transition pending → orphaned (graph has no live interrupt)."""
        ...

    def mark_failed(self, approval_id: str) -> None:
        """Transition pending → failed when the provider ``post()`` raises.

        Semantically distinct from ``orphaned`` (graph-side drift) — ``failed``
        means the external artefact was never created.  Rows in this state do
        not block :meth:`list_pending_for_thread` so future dispatches on the
        same thread are not wedged behind a never-posted approval.
        """
        ...

    def mark_cancelled(self, approval_id: str) -> None:
        """Transition pending/orphaned/failed → cancelled via ``abt approvals cancel``."""
        ...

    def mark_expired(self, approval_id: str) -> None:
        """Transition pending → expired on config_hash drift."""
        ...

    def get(self, approval_id: str) -> Approval | None: ...

    def list_pending_for_thread(self, thread_id: str) -> list[Approval]: ...

    def list_for_thread(self, thread_id: str) -> list[Approval]: ...

    def list_all(self, limit: int = 200) -> list[Approval]: ...

    def acquire_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        """Atomic TTL lease. Returns True if this caller owns the lease."""
        ...

    def release_thread_lease(self, thread_id: str, owner: str) -> None: ...

    def renew_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool: ...


# ---------------------------------------------------------------------------
# Optional capability protocols (backend-agnostic — opt-in, not required).
#
# The core :class:`ApprovalStore` protocol above is the mandatory contract
# every backend MUST satisfy (SQLite, InMemory, Postgres, Bedrock AgentCore
# Memory, …).  The protocols below describe *optional* persistence features
# that some backends naturally support (any SQL-ish store) and others do
# not (e.g. a semantic memory service like AgentCore Memory that does not
# expose arbitrary table creation).
#
# Callers MUST probe via ``isinstance(store, X)`` and degrade gracefully
# (log-only, explicit warning, …) when the backend opts out.  Forcing these
# methods into the core protocol would break every third-party provider
# the moment a new capability is added — keeping them separate means
# ``abt-core`` stays backend-agnostic by construction.
# ---------------------------------------------------------------------------


@runtime_checkable
class UnauthorizedAttemptLog(Protocol):
    """Optional capability: persistent audit log for unauthorized
    decisions.

    Backends that cannot provide append-only structured storage may skip
    this protocol — the resume phase falls back to ``log.warning`` only and
    loses the durable forensic trail, but continues to function.  Backends
    that CAN persist (SQLite, Postgres, DynamoDB, …) should implement it so
    compliance reviews can reconstruct "who tried to approve what, and when".
    """

    def append_unauthorized_attempt(self, approval_id: str, identity: str, reason: str) -> None:
        """Append one audit record.  Append-only — never updated."""
        ...

    def list_unauthorized_attempts(self, approval_id: str) -> list[UnauthorizedAttempt]:
        """Return every persisted attempt for *approval_id* (may be empty)."""
        ...


@runtime_checkable
class PendingPromptQueue(Protocol):
    """Optional capability: per-thread prompt queue.

    Used by ``abt dispatch`` to save user prompts that arrive while an
    approval is still pending on the same thread, so webhook-driven flows
    (Slack/Jira events → ``abt dispatch``) don't silently drop input.

    Backends that cannot queue data per thread may skip this protocol —
    ``dispatch_run.py`` falls back to a clear PAUSED warning ("your prompt
    was not persisted; resolve the pending approval and re-dispatch") so
    the user is never left wondering what happened.
    """

    def enqueue_pending_prompt(
        self,
        thread_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Queue *prompt* for *thread_id* — never dropped, never de-duplicated."""
        ...

    def list_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        """Return queued prompts for *thread_id* without removing them."""
        ...

    def drain_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        """Return AND delete every queued prompt for *thread_id* (atomic).

        Delete-before-return, so delivery is at-most-once: a process that dies after this call loses what it
        had not yet replayed. Callers re-enqueue the prompts they could not run (see ``replay_queued_prompts``).
        """
        ...


@runtime_checkable
class ApprovalStoreProvider(Protocol):
    """Factory contract for a pluggable :class:`ApprovalStore` backend."""

    @staticmethod
    def build(project_root: Path, config: dict[str, Any]) -> ApprovalStore:
        """Return an initialised store; MUST NOT raise on an empty ``config``."""
        ...
