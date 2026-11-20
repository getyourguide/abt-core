"""Approval data models — all frozen Pydantic, extra='forbid'."""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _utcnow() -> datetime:
    """Tz-aware UTC default for Approval timestamps.

    Consistent with every :class:`~abt.infra.approvals.store.ApprovalStore`
    backend (SQLite today, DynamoDB / Postgres / Bedrock AgentCore tomorrow):
    timestamps are exchanged as tz-aware UTC instants. Using a naive
    ``datetime.utcnow()`` here would leak into mixed-tz comparisons (e.g.
    :func:`abt.infra.approvals.resume.drift.compute_age_seconds` does
    ``datetime.now(tz=UTC) - row.created_at`` for staleness checks) and
    break the invariant the validator below enforces at the model boundary.
    """
    return datetime.now(tz=UTC)


def _require_utc_aware(value: datetime | None) -> datetime | None:
    """Enforce tz-aware UTC on :class:`Approval` timestamps at the model boundary.

    This is the one place every store backend round-trips through (reads
    re-instantiate :class:`Approval`), so rejecting naive datetimes here is
    enough to keep the invariant backend-agnostic. Non-UTC aware datetimes
    are normalised to UTC rather than rejected — callers that already did
    the right thing in a different zone aren't punished.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError(
            "naive datetime on Approval timestamp — every ApprovalStore backend "
            "must supply tz-aware UTC instants (use datetime.now(tz=UTC) or parse "
            "with a timezone); got a naive datetime."
        )
    return value.astimezone(UTC)


class ApprovalDecision(enum.StrEnum):
    """Binary outcome of an external approval."""

    approved = "approved"
    denied = "denied"


class ApprovalStatus(enum.StrEnum):
    """Lifecycle states for a persisted Approval row."""

    pending = "pending"
    resolved = "resolved"
    orphaned = "orphaned"  # LangGraph interrupt no longer alive
    cancelled = "cancelled"  # explicit abt approvals cancel
    expired = "expired"  # config hash mismatch on re-resolve
    failed = "failed"  # provider post() raised; approval never reached the external service


#: ``ApprovalPollResult.reason`` when ``poll`` skipped a decision because the adapter's own identity could not be
#: resolved. The resume phase must never turn a wait like this into an approval on timeout.
OWN_IDENTITY_UNRESOLVED = "own_identity_unresolved"


class ApprovalPollResult(BaseModel):
    """Result of one call to :meth:`BaseExternalApproval.fetch_decision`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["pending", "decided"]
    approved: bool | None = None
    decided_by: str = ""
    #: Why a pending result is not simply "nobody decided yet" (e.g. ``OWN_IDENTITY_UNRESOLVED``).
    reason: str = ""

    @classmethod
    def pending(cls, *, reason: str = "") -> ApprovalPollResult:
        return cls(status="pending", reason=reason)

    @classmethod
    def decided(cls, approved: bool, decided_by: str) -> ApprovalPollResult:
        return cls(status="decided", approved=approved, decided_by=decided_by)


class ApprovalMode(enum.StrEnum):
    """Runtime gate-selection mode resolved from CLI > workflow > project."""

    NORMAL = "normal"
    BYPASS_APPROVE = "bypass_approve"
    BYPASS_DENY = "bypass_deny"
    DISABLED = "disabled"


class EmptyConfig(BaseModel):
    """Default no-op ConfigSchema for adapters with no resource-level config."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class EmptyOptions(BaseModel):
    """Default no-op OptionsSchema for adapters with no per-workflow options."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class AuthorizedApprovers(BaseModel):
    """Who may approve a request (adapter-native identifiers).

    *users* — adapter-native user ids: Slack ``U042ALICE``, email, Jira accountId, …
    *groups* — adapter-native group names: ``mock-oncall``, ``data-platform``, …

    Empty set = "nobody can approve here" — fails closed at runtime.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    users: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)


class Approval(BaseModel):
    """Persisted approval row (stored in :class:`~abt.infra.approvals.store.ApprovalStore`).

    One row = one gated tool call. ``interrupt_id`` groups every row raised together
    in the same ``HumanInTheLoopMiddleware`` interrupt (one model turn can flag
    several tool calls at once — LangChain batches them into a single ``interrupt()``/
    ``Command(resume=...)`` unit, so the whole batch resumes together, not row by row).
    ``tool_call_id`` is LangChain's own ``tool_call["id"]`` — the correlation key needed
    to rebuild ``HITLResponse.decisions`` in the original tool-call order on resume.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    thread_id: str
    workflow_name: str
    #: Groups every row raised in the same interrupt() call (see class docstring).
    interrupt_id: str = ""
    #: LangChain's tool_call["id"] for this specific gated call within the batch.
    tool_call_id: str = ""
    tool_name: str
    tool_args_hash: str = ""
    resource_name: str
    resource_type: str = ""
    status: ApprovalStatus = ApprovalStatus.pending
    #: Opaque provider handle (e.g. ``{"ts": "...", "channel": "..."}``). ``None`` until provider posts.
    handle: dict[str, Any] | None = None
    #: Config with all ``SecretStr`` fields stripped — safe to persist on disk.
    config_nonsecret_json: str = "{}"
    #: SHA-256 over canonical JSON of the full config including secrets — used for drift detection.
    config_hash: str = ""
    #: Index of the prompt turn that triggered this approval (resume phase skips prior turns).
    prompt_index: int = 0
    created_at: datetime = Field(default_factory=_utcnow)
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision: ApprovalDecision | None = None

    # Backend-agnostic invariant: every ``ApprovalStore`` implementation
    # (SQLite, in-memory, future Postgres / AgentCore Memory / …) that
    # instantiates :class:`Approval` is forced through these validators,
    # so naive datetimes are rejected once and for all at the model edge.
    @field_validator("created_at", "decided_at", mode="after")
    @classmethod
    def _ensure_utc_approval(cls, value: datetime | None) -> datetime | None:
        return _require_utc_aware(value)


class UnauthorizedAttempt(BaseModel):
    """Persisted audit record for an attempted decision by an un-allowed identity.

    The ``BaseExternalApproval.poll`` authorization callback writes one of
    these every time a decision arrives from an identity that is not listed
    in :class:`AuthorizedApprovers`.  Retained indefinitely so compliance
    reviews can reconstruct "who tried to approve / deny what, and when".
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    identity: str
    reason: str
    attempted_at: datetime = Field(default_factory=_utcnow)

    @field_validator("attempted_at", mode="after")
    @classmethod
    def _ensure_utc_attempt(cls, value: datetime) -> datetime:
        return _require_utc_aware(value)  # type: ignore[return-value]


class PendingPrompt(BaseModel):
    """A user prompt queued while an approval was still pending.

    Persisted per ``thread_id`` so the operator (or a webhook orchestrator)
    can drain queued prompts once the approval resolves and nothing is lost
    when users keep chatting with the bot during the "pause" window.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    thread_id: str
    prompt: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    enqueued_at: datetime = Field(default_factory=_utcnow)

    @field_validator("enqueued_at", mode="after")
    @classmethod
    def _ensure_utc_prompt(cls, value: datetime) -> datetime:
        return _require_utc_aware(value)  # type: ignore[return-value]


__all__ = [
    "OWN_IDENTITY_UNRESOLVED",
    "Approval",
    "ApprovalDecision",
    "ApprovalMode",
    "ApprovalPollResult",
    "ApprovalStatus",
    "AuthorizedApprovers",
    "EmptyConfig",
    "EmptyOptions",
    "PendingPrompt",
    "UnauthorizedAttempt",
]
