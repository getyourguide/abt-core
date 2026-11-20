"""Unit tests for :class:`ExternalApprovalGate` post-failure handling.

When the external provider's ``request_prompt()`` raises (Slack outage, Jira
credentials wrong, network partition, ...), :meth:`ExternalApprovalGate.post_batch`
must:

1. mark the persisted row as ``failed`` so it no longer blocks the thread
   via :meth:`list_pending_for_thread` (i.e. future dispatches are not
   wedged behind a never-posted approval);
2. deny every OTHER member of the same batch that DID post successfully
   (fail-closed — a half-posted batch can't be left with no way forward);
3. return ``False`` from ``post_batch`` so the caller knows to auto-resume
   the whole batch with an all-reject decision, instead of letting the
   exception propagate.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from abt.contracts.confirmation import ConfirmationRequest
from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.gate import ExternalApprovalGate, PendingBatch, PendingMember
from abt.infra.approvals.models import (
    ApprovalDecision,
    ApprovalPollResult,
    ApprovalStatus,
    EmptyConfig,
    EmptyOptions,
)
from abt.infra.approvals.store import InMemoryApprovalStore


class _BoomAdapter(BaseExternalApproval):
    """Adapter whose ``post`` always raises the configured exception."""

    ConfigSchema = EmptyConfig
    OptionsSchema = EmptyOptions

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def post(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: BaseModel,
        options: BaseModel,
    ) -> dict:
        raise self._exc

    async def fetch_decision(self, handle: dict, *, config: BaseModel, options: BaseModel) -> ApprovalPollResult:
        return ApprovalPollResult.pending()

    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: BaseModel,
        options: BaseModel | None,
    ) -> None:
        return None


def _make_gate(adapter: BaseExternalApproval, store: InMemoryApprovalStore) -> ExternalApprovalGate:
    return ExternalApprovalGate(
        store=store,
        external_approval=adapter,
        config=EmptyConfig(),
        options=EmptyOptions(),
        thread_id="thr_boom",
        workflow_name="wf_boom",
        prompt_index=0,
        resource_name="slack_default",
        resource_type="slack",
        config_nonsecret_json="{}",
        config_hash="deadbeef",
    )


def _batch(*names: str, interrupt_id: str = "int_1") -> PendingBatch:
    return PendingBatch(
        interrupt_id=interrupt_id,
        members=tuple(
            PendingMember(tool_call_id=f"tc_{n}", tool_name=n, tool_args={"table": "users"}, description="")
            for n in names
        ),
    )


@pytest.mark.asyncio
async def test_gate_marks_row_failed_when_post_raises() -> None:
    """post() raises -> row moves to ``failed``, post_batch returns False."""
    store = InMemoryApprovalStore()
    gate = _make_gate(_BoomAdapter(RuntimeError("slack: invalid_thread_ts")), store)

    ok = await gate.post_batch(_batch("delete_records"))

    assert ok is False
    approvals = store.list_all()
    assert len(approvals) == 1
    stored = approvals[0]
    assert stored.status == ApprovalStatus.failed
    # Handle was never updated (post() never returned).
    assert stored.handle is None


@pytest.mark.asyncio
async def test_failed_row_does_not_block_future_dispatches_on_thread() -> None:
    """After post() fails, ``list_pending_for_thread`` must not return the row
    — otherwise the next dispatch on the same thread would refuse to run."""
    store = InMemoryApprovalStore()
    gate = _make_gate(_BoomAdapter(ConnectionError("slack down")), store)

    await gate.post_batch(_batch("delete_records"))

    pending = store.list_pending_for_thread("thr_boom")
    assert pending == [], "failed rows must not count as pending-for-thread"


@pytest.mark.asyncio
async def test_partial_post_failure_denies_the_batch_mate_that_did_post() -> None:
    """One member's ``post()`` failing must fail-close the WHOLE batch —
    a sibling that already posted successfully gets denied too, since the
    caller is about to auto-resume the batch with an all-reject decision."""
    store = InMemoryApprovalStore()

    class _FirstOkThenBoom(BaseExternalApproval):
        ConfigSchema = EmptyConfig
        OptionsSchema = EmptyOptions

        async def post(self, req: ConfirmationRequest, approval_id: str, *, config: Any, options: Any) -> dict:
            if req.tool_name == "echo_message":
                return {"channel": "C1", "ts": "1.0"}
            raise RuntimeError("slack 503")

        async def fetch_decision(self, *a: Any, **k: Any) -> ApprovalPollResult:
            return ApprovalPollResult.pending()

        async def update_resolved(self, *a: Any, **k: Any) -> None:
            return None

    gate = _make_gate(_FirstOkThenBoom(), store)
    ok = await gate.post_batch(_batch("echo_message", "delete_records"))

    assert ok is False
    rows = {r.tool_name: r for r in store.list_all()}
    assert rows["delete_records"].status == ApprovalStatus.failed
    # The sibling that DID post is fail-closed denied, not left dangling pending.
    assert rows["echo_message"].status == ApprovalStatus.resolved
    assert rows["echo_message"].decision == ApprovalDecision.denied


@pytest.mark.asyncio
async def test_cancel_accepts_failed_rows() -> None:
    """``mark_cancelled`` must also accept ``failed`` rows so operators can
    clean up audit rows via ``abt approvals cancel`` without having to
    manipulate the DB by hand."""
    store = InMemoryApprovalStore()
    gate = _make_gate(_BoomAdapter(ValueError("boom")), store)
    await gate.post_batch(_batch("delete_records"))

    [row] = store.list_all()
    assert row.status == ApprovalStatus.failed

    store.mark_cancelled(row.approval_id)
    assert store.get(row.approval_id).status == ApprovalStatus.cancelled


@pytest.mark.asyncio
async def test_existing_row_of_any_status_is_never_reposted() -> None:
    """Idempotency is purely id-existence based: posting happens outside any replayable graph node, so a second
    ``post_batch`` call for the SAME batch (same thread/interrupt/tool_call
    triple) — regardless of the existing row's status — must never re-post.
    A genuinely new attempt (e.g. the LLM re-emitting the tool call) gets a
    fresh ``tool_call_id`` and therefore a fresh deterministic id naturally,
    with no probing required.
    """
    store = InMemoryApprovalStore()
    call_count = {"n": 0}

    class _CountingBoomAdapter(_BoomAdapter):
        async def post(self, req: ConfirmationRequest, approval_id: str, *, config: Any, options: Any) -> dict:
            call_count["n"] += 1
            raise self._exc

    adapter = _CountingBoomAdapter(RuntimeError("x"))
    batch = _batch("delete_records")

    gate_a = _make_gate(adapter, store)
    await gate_a.post_batch(batch)
    assert call_count["n"] == 1
    assert store.list_all()[0].status == ApprovalStatus.failed

    # Re-running post_batch for the IDENTICAL batch (same deterministic id) —
    # e.g. an operator re-running `abt dispatch` — must not re-post.
    gate_b = _make_gate(adapter, store)
    ok = await gate_b.post_batch(batch)
    assert ok is True, "no member needed posting — the existing row is skipped, not treated as a failure"
    assert call_count["n"] == 1, "post() must not fire again for an already-existing row"
    assert len(store.list_all()) == 1, "no duplicate row is created"


@pytest.mark.asyncio
async def test_args_too_large_to_show_are_never_posted_and_the_batch_is_denied() -> None:
    """An approver must not approve args they could not read: the real Slack adapter refuses to post them."""
    from unittest.mock import patch

    from pydantic import SecretStr

    from abt.adapters.slack.approvals import SlackApprovalConfig, SlackApprovalOptions, SlackExternalApproval
    from abt.infra.approvals.tool_args import MAX_DISPLAY_CHARS

    class _Client:
        posted = 0

        def chat_postMessage(self, **_kw: Any) -> dict:
            _Client.posted += 1
            return {"channel": "C1", "ts": "1.0"}

    store = InMemoryApprovalStore()
    gate = ExternalApprovalGate(
        store=store,
        external_approval=SlackExternalApproval(),
        config=SlackApprovalConfig(bot_token=SecretStr("xoxb-test"), channel_id="C1"),
        options=SlackApprovalOptions(),
        thread_id="thr_big",
        workflow_name="wf_big",
        resource_name="slack_default",
        resource_type="slack",
    )
    member = PendingMember(
        tool_call_id="tc_big", tool_name="shell", tool_args={"cmd": "x" * (MAX_DISPLAY_CHARS + 1)}, description=""
    )

    with patch("abt.adapters.slack.approvals._slack_webclient", return_value=_Client()):
        ok = await gate.post_batch(PendingBatch(interrupt_id="int_big", members=(member,)))

    assert ok is False
    assert _Client.posted == 0
    assert [a.status for a in store.list_all()] == [ApprovalStatus.failed]


@pytest.mark.asyncio
async def test_an_oversized_later_member_leaves_no_earlier_member_posted() -> None:
    from unittest.mock import patch

    from pydantic import SecretStr

    from abt.adapters.slack.approvals import SlackApprovalConfig, SlackApprovalOptions, SlackExternalApproval
    from abt.infra.approvals.tool_args import MAX_DISPLAY_CHARS

    class _Client:
        posted = 0

        def chat_postMessage(self, **_kw: Any) -> dict:
            _Client.posted += 1
            return {"channel": "C1", "ts": "1.0"}

    store = InMemoryApprovalStore()
    gate = ExternalApprovalGate(
        store=store,
        external_approval=SlackExternalApproval(),
        config=SlackApprovalConfig(bot_token=SecretStr("xoxb-test"), channel_id="C1"),
        options=SlackApprovalOptions(),
        thread_id="thr_two",
        workflow_name="wf_two",
        resource_name="slack_default",
        resource_type="slack",
    )
    ok_member = PendingMember(tool_call_id="tc_ok", tool_name="read", tool_args={"a": 1}, description="")
    big_member = PendingMember(
        tool_call_id="tc_big", tool_name="shell", tool_args={"cmd": "x" * (MAX_DISPLAY_CHARS + 1)}, description=""
    )

    with patch("abt.adapters.slack.approvals._slack_webclient", return_value=_Client()):
        ok = await gate.post_batch(PendingBatch(interrupt_id="int_two", members=(ok_member, big_member)))

    assert ok is False
    assert _Client.posted == 0, "the valid member must not be posted when a batch-mate cannot be"
    assert sorted(a.status for a in store.list_all()) == [ApprovalStatus.failed, ApprovalStatus.failed]


@pytest.mark.asyncio
async def test_a_post_failure_midway_resolves_the_members_already_posted_as_denied() -> None:
    resolved: list[tuple[dict, ApprovalDecision, str]] = []

    class _Adapter(_BoomAdapter):
        async def post(self, req: ConfirmationRequest, approval_id: str, **_kw: Any) -> dict:
            if req.tool_name == "second":
                raise RuntimeError("slack 503")
            return {"ts": "1.0"}

        async def update_resolved(self, handle: dict, decision: ApprovalDecision, decided_by: str, **_kw: Any) -> None:
            resolved.append((handle, decision, decided_by))

    store = InMemoryApprovalStore()
    gate = _make_gate(_Adapter(RuntimeError("unused")), store)

    ok = await gate.post_batch(_batch("first", "second"))

    assert ok is False
    assert resolved == [({"ts": "1.0"}, ApprovalDecision.denied, "abt://post_failure")]
