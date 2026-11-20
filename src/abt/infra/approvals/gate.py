"""Approval gates for ``abt dispatch``.

- :class:`ExternalApprovalGate` — persists one row per gated tool call in a
  batch, posts each to its provider (Slack / Jira / …). The pause itself is
  raised natively by ``HumanInTheLoopMiddleware`` (see
  :mod:`abt.runtime.agent_factory`) — this gate does not call
  ``interrupt()`` itself, it only reacts to a pause that already happened.
- :class:`AutoApproveGate` — bypass=approve; loud WARNING banner each call.
- :class:`AutoDenyGate`    — bypass=deny; loud WARNING banner each call.

Kept as classes (not bare functions) deliberately: this is the extensibility
point for approval sources — a future adapter (PagerDuty, ServiceNow, a
custom in-house queue) plugs in here the same way Slack/Jira do today.
"""

from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from abt.infra.approvals.tool_args import tool_args_hash
from abt.log import get_logger

if TYPE_CHECKING:
    from pydantic import BaseModel

    from abt.infra.approvals.external_approval import BaseExternalApproval
    from abt.infra.approvals.store import ApprovalStore

log = get_logger(__name__)

_BYPASS_BANNER = """\
\033[33m⚠  BYPASS ACTIVE: approvals={mode} (source={source})
   All confirmation_required tools will be auto-{verb} for this run.\033[0m"""


@dataclass(frozen=True)
class PendingMember:
    """One gated tool call within a paused ``HumanInTheLoopMiddleware`` batch."""

    tool_call_id: str
    tool_name: str
    tool_args: dict[str, Any]
    description: str


@dataclass(frozen=True)
class PendingBatch:
    """A live HITL interrupt, decoded and correlated back to real tool_call ids
    (see :func:`extract_pending_batch` for how)."""

    interrupt_id: str
    members: tuple[PendingMember, ...]


def approval_id_for(thread_id: str, interrupt_id: str, tool_call_id: str) -> str:
    """Deterministic id for one batch member — re-running a dispatch before
    anything resolves is then a no-op (the row already exists) instead of a
    duplicate post."""
    raw = f"{thread_id}:{interrupt_id}:{tool_call_id}"
    return "ap_" + hashlib.sha256(raw.encode()).hexdigest()[:20]


async def extract_pending_batch(
    agent: Any,
    *,
    checkpoint_configurable: dict[str, Any],
    interrupt_on_names: frozenset[str],
) -> PendingBatch | None:
    """Read the live interrupt (if any) off graph state via ``aget_state``.

    Returns ``None`` when there's no live interrupt — the run isn't actually
    paused for approval (or a racing dispatch already resolved it).
    """
    state = await agent.aget_state({"configurable": checkpoint_configurable})
    return pending_batch_from_state(state, interrupt_on_names=interrupt_on_names)


def pending_batch_from_state(state: Any, *, interrupt_on_names: frozenset[str]) -> PendingBatch | None:
    """Decode the live interrupt of an already fetched graph *state* (see :func:`extract_pending_batch`)."""
    from langchain_core.messages import AIMessage

    interrupts = getattr(state, "interrupts", None)
    if not interrupts:
        return None
    interrupt = interrupts[0]
    hitl_request = interrupt.value
    action_requests = hitl_request.get("action_requests", [])
    if not action_requests:
        return None

    # ActionRequest carries no tool_call_id, only name/args/description — recover
    # it by replaying the middleware's own name-filter over the paused AIMessage.
    # This only reconstructs a *name* filter — if interrupt_on ever grows a
    # per-tool `when` predicate (arg-dependent gating), this replay can no
    # longer tell which same-named calls the middleware actually paused on.
    # The count-mismatch check below still fails safe (bubbles up, no crash),
    # it just stops being able to tell the two failure modes apart.
    messages = (state.values or {}).get("messages", [])
    last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    tool_calls = [tc for tc in (last_ai.tool_calls if last_ai else []) if tc["name"] in interrupt_on_names]

    if len(tool_calls) != len(action_requests):
        log.error(
            "[approvals] interrupt_id=%s: %d action_requests but %d matching tool_calls "
            "recovered from state — cannot reliably correlate; treating as no pending batch.",
            interrupt.id,
            len(action_requests),
            len(tool_calls),
        )
        return None

    members = tuple(
        PendingMember(
            tool_call_id=tc["id"],
            tool_name=ar["name"],
            tool_args=ar.get("args", {}),
            description=ar.get("description", ""),
        )
        for ar, tc in zip(action_requests, tool_calls, strict=True)
    )
    return PendingBatch(interrupt_id=interrupt.id, members=members)


class ExternalApprovalGate:
    """Posts every member of a paused HITL batch to the external provider and
    persists one :class:`~abt.infra.approvals.models.Approval` row each.

    The graph is already paused by the time :meth:`post_batch` runs —
    posting happens outside any replayable tool node, so it needs no per-call idempotency probing
    or decision-cache replay protection: each member's id is deterministic
    (:func:`approval_id_for`), so re-running this after a no-op dispatch
    (nothing decided yet) just skips rows that already exist.
    """

    def __init__(
        self,
        *,
        store: ApprovalStore,
        external_approval: BaseExternalApproval,
        config: BaseModel,
        options: BaseModel,
        thread_id: str,
        workflow_name: str,
        agent_name: str = "",
        prompt_index: int = 0,
        resource_name: str = "",
        resource_type: str = "",
        config_nonsecret_json: str = "{}",
        config_hash: str = "",
    ) -> None:
        self._store = store
        self._ea = external_approval
        self._config = config
        self._options = options
        self._thread_id = thread_id
        self._workflow_name = workflow_name
        self._agent_name = agent_name
        self._prompt_index = prompt_index
        self._resource_name = resource_name
        self._resource_type = resource_type
        self._config_nonsecret_json = config_nonsecret_json
        self._config_hash = config_hash

    async def post_batch(self, batch: PendingBatch) -> bool:
        """Persist + post every member; returns ``True`` iff every post succeeded.

        Every member is validated (:meth:`BaseExternalApproval.preflight`: size and render errors) before any
        is posted, so one bad member cannot leave its batch-mates' prompts live. On a failure the caller is
        responsible for auto-denying the whole batch and resuming — a half-posted batch can't be left paused
        with no way forward — and members that already posted are resolved as denied here.
        """
        import asyncio

        todo: list[tuple[str, PendingMember, Any]] = []
        for member in batch.members:
            approval_id = approval_id_for(self._thread_id, batch.interrupt_id, member.tool_call_id)
            existing = await asyncio.to_thread(self._store.get, approval_id)
            if existing is not None:
                continue  # already posted by an earlier dispatch on this same pending batch
            todo.append((approval_id, member, self._request_for(approval_id, member)))

        all_posted = True
        if not await self._preflight_ok(todo):
            for approval_id, member, _ in todo:
                await self._create_row(batch, approval_id, member)
                await self._mark_failed(approval_id)
            all_posted = False
        else:
            for approval_id, member, req in todo:
                await self._create_row(batch, approval_id, member)
                try:
                    handle = await self._ea.request_prompt(req, approval_id, config=self._config, options=self._options)
                except Exception as exc:
                    log.error(
                        "[approvals] post() failed for approval_id=%s tool=%r (%s); rest of batch will be denied.",
                        approval_id,
                        member.tool_name,
                        exc,
                        exc_info=True,
                    )
                    await self._mark_failed(approval_id)
                    all_posted = False
                    continue
                await asyncio.to_thread(self._store.update_handle, approval_id, handle)

        if not all_posted:
            await self._deny_posted_members(batch)
        return all_posted

    def _request_for(self, approval_id: str, member: PendingMember) -> Any:
        from abt.contracts.confirmation import ConfirmationRequest

        return ConfirmationRequest(
            request_id=approval_id,
            source="tool_call",
            agent_name=self._agent_name,
            tool_name=member.tool_name,
            tool_args=member.tool_args,
            metadata={"workflow_name": self._workflow_name, "thread_id": self._thread_id},
        )

    async def _preflight_ok(self, todo: list[tuple[str, PendingMember, Any]]) -> bool:
        for approval_id, member, req in todo:
            try:
                await self._ea.preflight(req, approval_id, config=self._config, options=self._options)
            except Exception as exc:
                log.error(
                    "[approvals] approval_id=%s tool=%r cannot be posted (%s); the whole batch will be denied "
                    "and nothing is posted.",
                    approval_id,
                    member.tool_name,
                    exc,
                )
                return False
        return True

    async def _create_row(self, batch: PendingBatch, approval_id: str, member: PendingMember) -> None:
        import asyncio

        from abt.infra.approvals.models import Approval, ApprovalStatus

        row = Approval(
            approval_id=approval_id,
            thread_id=self._thread_id,
            workflow_name=self._workflow_name,
            interrupt_id=batch.interrupt_id,
            tool_call_id=member.tool_call_id,
            tool_name=member.tool_name,
            tool_args_hash=tool_args_hash(member.tool_args),
            resource_name=self._resource_name,
            resource_type=self._resource_type,
            status=ApprovalStatus.pending,
            handle=None,
            config_nonsecret_json=self._config_nonsecret_json,
            config_hash=self._config_hash,
            prompt_index=self._prompt_index,
        )
        await asyncio.to_thread(self._store.create, row)

    async def _mark_failed(self, approval_id: str) -> None:
        import asyncio

        try:
            await asyncio.to_thread(self._store.mark_failed, approval_id)
        except Exception as store_exc:
            # Best-effort: the original failure is what matters — a broken store write here must not mask it or
            # crash the batch (the caller still needs `all_posted=False` to fail closed and resume with an
            # all-reject decision).
            log.error("[approvals] mark_failed(%s) raised after post failure: %s", approval_id, store_exc)

    async def _deny_posted_members(self, batch: PendingBatch) -> None:
        """Fail-closed: deny every member that DID post (store row and the prompt in Slack/Jira), so nothing
        stays open for a human to approve after the caller resumes the whole batch as denied."""
        import asyncio

        from abt.infra.approvals.models import ApprovalDecision, ApprovalStatus

        for member in batch.members:
            approval_id = approval_id_for(self._thread_id, batch.interrupt_id, member.tool_call_id)
            try:
                row = await asyncio.to_thread(self._store.get, approval_id)
                if row is not None and row.status == ApprovalStatus.pending:
                    await asyncio.to_thread(
                        self._store.update_decision, approval_id, ApprovalDecision.denied, "abt://post_failure"
                    )
                    if row.handle:
                        await self._ea.mark_resolved(
                            row.handle,
                            ApprovalDecision.denied,
                            "abt://post_failure",
                            config=self._config,
                            options=self._options,
                        )
            except Exception as store_exc:
                log.error(
                    "[approvals] fail-closed deny of approval_id=%s raised (%s); the caller still resumes "
                    "the whole batch as denied, this only affects the store-side audit row.",
                    approval_id,
                    store_exc,
                )


class AutoApproveGate:
    """Bypass gate — auto-approves every gated tool call (bypass=approve).

    Emits a loud WARNING banner on every invocation so misuse is visible
    in logs and the audit trail. Implements ``request()`` like any
    other :class:`~abt.contracts.confirmation.ConfirmationGate` so
    :mod:`abt.infra.approvals.resolve_interactive` can treat it uniformly
    with CLI TTY / serve-API SSE gates instead of special-casing it.
    """

    def __init__(self, *, source: str = "unknown") -> None:
        self._source = source

    @property
    def source(self) -> str:
        return self._source

    async def request(self, req: Any) -> Any:
        from abt.contracts.confirmation import ConfirmationDecision

        _print_bypass_banner(mode="approve", source=self._source)
        return ConfirmationDecision(approved=True, reason=f"bypass:approve (source={self._source})")


class AutoDenyGate:
    """Bypass gate — auto-denies every gated tool call (bypass=deny or memory-backend-fallback).

    Emits a loud WARNING banner on every invocation. See
    :class:`AutoApproveGate` for why it implements ``request()``.
    """

    def __init__(self, *, source: str = "unknown", reason: str = "bypass:deny") -> None:
        self._source = source
        self._reason = reason

    @property
    def reason(self) -> str:
        return self._reason

    async def request(self, req: Any) -> Any:
        from abt.contracts.confirmation import ConfirmationDecision

        _print_bypass_banner(mode="deny", source=self._source)
        return ConfirmationDecision(approved=False, reason=self._reason)


def _print_bypass_banner(*, mode: str, source: str) -> None:
    verb = "approved" if mode == "approve" else "denied"
    banner = _BYPASS_BANNER.format(mode=mode, source=source, verb=verb)
    print(banner, file=sys.stderr)


__all__ = [
    "AutoApproveGate",
    "AutoDenyGate",
    "ExternalApprovalGate",
    "PendingBatch",
    "PendingMember",
    "approval_id_for",
    "extract_pending_batch",
    "pending_batch_from_state",
]
