"""Coverage tests for approval gates.

Targets:

- :func:`extract_pending_batch` correlating ``HITLRequest.action_requests``
  (which carry no ``tool_call_id``) back to real tool_call ids by replaying
  the middleware's own name-based filter over ``state.values["messages"]``.
- :class:`ExternalApprovalGate.post_batch` — persists + posts every batch
  member, is idempotent across a no-op re-dispatch, and fail-closed-denies
  the whole batch when one member's ``post()`` raises.
- :class:`AutoApproveGate` / :class:`AutoDenyGate` banner emission (bypass modes).
"""

from __future__ import annotations

from typing import Any

import pytest

from abt.contracts.confirmation import ConfirmationRequest
from abt.infra.approvals.gate import AutoApproveGate, AutoDenyGate, ExternalApprovalGate
from abt.infra.approvals.models import (
    EmptyConfig,
    EmptyOptions,
)
from abt.infra.approvals.store import InMemoryApprovalStore

# ---------------------------------------------------------------------------
# AutoApproveGate / AutoDenyGate — banners + decision shape
# ---------------------------------------------------------------------------


class TestAutoApproveGate:
    @pytest.mark.asyncio
    async def test_request_approves_and_emits_banner(self, capsys: pytest.CaptureFixture) -> None:
        gate = AutoApproveGate(source="cli:--bypass-approvals")
        decision = await gate.request(object())
        assert decision.approved is True
        err = capsys.readouterr().err
        assert "BYPASS ACTIVE" in err
        assert "approve" in err
        assert gate.source == "cli:--bypass-approvals"

    def test_default_source_unknown(self) -> None:
        assert AutoApproveGate().source == "unknown"


class TestAutoDenyGate:
    @pytest.mark.asyncio
    async def test_request_denies_and_emits_banner(self, capsys: pytest.CaptureFixture) -> None:
        gate = AutoDenyGate(source="memory_backend_fallback")
        decision = await gate.request(object())
        assert decision.approved is False
        assert decision.reason == "bypass:deny"
        err = capsys.readouterr().err
        assert "BYPASS ACTIVE" in err
        assert "deny" in err

    @pytest.mark.asyncio
    async def test_custom_reason_propagates(self) -> None:
        gate = AutoDenyGate(source="x", reason="memory_backend_no_persistence")
        decision = await gate.request(object())
        assert decision.reason == "memory_backend_no_persistence"


# ---------------------------------------------------------------------------
# ExternalApprovalGate — resume_value branches + mark_failed-after-post-failure
# ---------------------------------------------------------------------------


class _RecordingExternalApproval:
    """Stand-in that records request_prompt calls; can fail or pass through."""

    def __init__(
        self,
        *,
        post_exc: Exception | None = None,
        handle: dict | None = None,
    ) -> None:
        self.calls = 0
        self._exc = post_exc
        self._handle = handle or {"channel": "C1", "ts": "1.0"}

    async def preflight(self, req: Any, approval_id: str, *, config: Any, options: Any) -> None:
        return None

    async def request_prompt(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: Any,
        options: Any,
    ) -> dict:
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._handle


def _build_gate(
    store: Any,
    adapter: _RecordingExternalApproval,
) -> ExternalApprovalGate:
    return ExternalApprovalGate(
        store=store,
        external_approval=adapter,
        config=EmptyConfig(),
        options=EmptyOptions(),
        thread_id="thr_test",
        workflow_name="wf_x",
        prompt_index=0,
        resource_name="slack_default",
        resource_type="slack",
        config_nonsecret_json="{}",
        config_hash="abc",
    )


class _FakeToolCall(dict):
    """Minimal stand-in for a LangChain ``ToolCall`` TypedDict (dict subclass)."""


def _ai_message_with_tool_calls(tool_calls: list[dict]) -> Any:
    """Real ``AIMessage`` — ``extract_pending_batch`` filters on ``isinstance(m, AIMessage)``."""
    from langchain_core.messages import AIMessage

    return AIMessage(content="", tool_calls=tool_calls)


class _FakeInterrupt:
    def __init__(self, value: dict, id: str = "int_1") -> None:
        self.value = value
        self.id = id


class _FakeStateSnapshot:
    def __init__(self, *, interrupts: tuple, messages: list) -> None:
        self.interrupts = interrupts
        self.values = {"messages": messages}


class _FakeAgent:
    """Stands in for a compiled LangGraph agent — only ``aget_state`` is used
    by :func:`extract_pending_batch`."""

    def __init__(self, state: _FakeStateSnapshot) -> None:
        self._state = state

    async def aget_state(self, config: dict) -> _FakeStateSnapshot:
        del config
        return self._state


def _hitl_request(names: list[str]) -> dict:
    return {
        "action_requests": [{"name": n, "args": {"x": i}, "description": f"call {n}"} for i, n in enumerate(names)],
        "review_configs": [{"action_name": n, "allowed_decisions": ["approve", "reject"]} for n in names],
    }


class TestExtractPendingBatch:
    @pytest.mark.asyncio
    async def test_no_interrupts_returns_none(self) -> None:
        from abt.infra.approvals.gate import extract_pending_batch

        agent = _FakeAgent(_FakeStateSnapshot(interrupts=(), messages=[]))
        out = await extract_pending_batch(agent, checkpoint_configurable={}, interrupt_on_names=frozenset({"t"}))
        assert out is None

    @pytest.mark.asyncio
    async def test_correlates_action_requests_to_tool_call_ids_in_order(self) -> None:
        from abt.infra.approvals.gate import extract_pending_batch

        tool_calls = [
            _FakeToolCall(id="tc_1", name="delete_records", args={"x": 0}),
            _FakeToolCall(id="tc_2", name="send_email", args={"x": 1}),
        ]
        state = _FakeStateSnapshot(
            interrupts=(_FakeInterrupt(_hitl_request(["delete_records", "send_email"]), id="int_x"),),
            messages=[_ai_message_with_tool_calls(tool_calls)],
        )
        agent = _FakeAgent(state)
        batch = await extract_pending_batch(
            agent,
            checkpoint_configurable={},
            interrupt_on_names=frozenset({"delete_records", "send_email"}),
        )
        assert batch is not None
        assert batch.interrupt_id == "int_x"
        assert [m.tool_call_id for m in batch.members] == ["tc_1", "tc_2"]
        assert [m.tool_name for m in batch.members] == ["delete_records", "send_email"]

    @pytest.mark.asyncio
    async def test_mismatched_counts_returns_none(self) -> None:
        """A correlation mismatch (e.g. a stale/mid-transition state) must
        fail closed to "nothing to extract", never guess a pairing."""
        from abt.infra.approvals.gate import extract_pending_batch

        state = _FakeStateSnapshot(
            interrupts=(_FakeInterrupt(_hitl_request(["delete_records", "send_email"])),),
            messages=[_ai_message_with_tool_calls([_FakeToolCall(id="tc_1", name="delete_records", args={})])],
        )
        agent = _FakeAgent(state)
        batch = await extract_pending_batch(
            agent, checkpoint_configurable={}, interrupt_on_names=frozenset({"delete_records", "send_email"})
        )
        assert batch is None


class TestExternalApprovalGatePostBatch:
    def _batch(self, *, names: list[str]) -> object:
        from abt.infra.approvals.gate import PendingBatch, PendingMember

        return PendingBatch(
            interrupt_id="int_1",
            members=tuple(
                PendingMember(tool_call_id=f"tc_{i}", tool_name=n, tool_args={"x": i}, description="")
                for i, n in enumerate(names)
            ),
        )

    @pytest.mark.asyncio
    async def test_posts_every_member_and_persists_rows(self) -> None:
        store = InMemoryApprovalStore()
        adapter = _RecordingExternalApproval()
        gate = _build_gate(store, adapter)

        ok = await gate.post_batch(self._batch(names=["delete_records", "send_email"]))
        assert ok is True
        assert adapter.calls == 2
        rows = store.list_all()
        assert len(rows) == 2
        assert {r.interrupt_id for r in rows} == {"int_1"}
        assert {r.tool_call_id for r in rows} == {"tc_0", "tc_1"}
        from abt.infra.approvals.models import ApprovalStatus

        assert all(r.status == ApprovalStatus.pending for r in rows)
        assert all(r.handle == {"channel": "C1", "ts": "1.0"} for r in rows)

    @pytest.mark.asyncio
    async def test_rerunning_a_no_op_dispatch_skips_existing_rows(self) -> None:
        """Re-running ``post_batch`` for a batch nothing has resolved yet
        must not re-post — the deterministic id already exists."""
        store = InMemoryApprovalStore()
        adapter = _RecordingExternalApproval()
        gate = _build_gate(store, adapter)
        batch = self._batch(names=["delete_records"])

        await gate.post_batch(batch)
        assert adapter.calls == 1
        await gate.post_batch(batch)
        assert adapter.calls == 1, "existing row must not be re-posted"

    @pytest.mark.asyncio
    async def test_partial_post_failure_denies_the_whole_batch(self) -> None:
        """When one member's ``post()`` raises, the caller can't leave the
        batch half-posted — every member that DID post gets denied too, and
        ``post_batch`` returns False so the caller resumes with an all-reject
        decision."""
        store = InMemoryApprovalStore()

        class _FlakyApproval:
            def __init__(self) -> None:
                self.calls = 0

            async def preflight(self, req: Any, approval_id: str, *, config: Any, options: Any) -> None:
                return None

            async def request_prompt(self, req: Any, approval_id: str, *, config: Any, options: Any) -> dict:
                self.calls += 1
                if req.tool_name == "send_email":
                    raise RuntimeError("slack 503")
                return {"channel": "C1", "ts": "1.0"}

        adapter = _FlakyApproval()
        gate = _build_gate(store, adapter)  # type: ignore[arg-type]

        ok = await gate.post_batch(self._batch(names=["delete_records", "send_email"]))
        assert ok is False

        from abt.infra.approvals.models import ApprovalDecision, ApprovalStatus

        rows = {r.tool_name: r for r in store.list_all()}
        assert rows["send_email"].status == ApprovalStatus.failed
        # The member that DID post is fail-closed denied, not left pending.
        assert rows["delete_records"].status == ApprovalStatus.resolved
        assert rows["delete_records"].decision == ApprovalDecision.denied
