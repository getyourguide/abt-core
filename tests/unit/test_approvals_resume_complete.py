"""Comprehensive tests for the approvals resume phase orchestration (batch model).

Covers branches in :mod:`abt.infra.approvals.resume` that
``test_approvals_resume_phase`` and ``test_approvals_hook_dispatch`` do not:

- :func:`run_resume_phase` lease-busy short-circuit, empty-pending
  short-circuit, end-to-end single- and multi-row-batch iteration.
- :func:`_process_one_batch` resource-missing, config-drift, handle-recovery,
  shared-batch-timeout, missing-handle, poll-exception, and
  poll-still-pending branches — including the batch-withholding behavior
  (a batch does not resume until EVERY member has a decision).
- :func:`_finalize_batch` happy path (single- and multi-row), the
  ``GraphInterrupt`` re-interrupt branch, the CAS-lost-aborts-batch branch,
  and the fail-closed-row-tolerated-without-adapter branch.
- :mod:`abt.infra.approvals.resume.drift` helpers: ``get_approval_wait_timeout``,
  ``get_approval_timeout_action``, ``get_batch_wait_timeout``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from abt.infra.approvals.models import (
    OWN_IDENTITY_UNRESOLVED,
    Approval,
    ApprovalDecision,
    ApprovalPollResult,
    ApprovalStatus,
    AuthorizedApprovers,
    EmptyConfig,
    EmptyOptions,
)
from abt.infra.approvals.resource import ResolvedApprovalResource
from abt.infra.approvals.resume import (
    ResumeOutcome,
    ResumePhaseResult,
    run_resume_phase,
)
from abt.infra.approvals.resume.drift import (
    get_approval_timeout_action,
    get_approval_wait_timeout,
    get_batch_wait_timeout,
)
from abt.infra.approvals.resume.finalize import _finalize_batch
from abt.infra.approvals.resume.orchestrator import _process_one_batch
from abt.infra.approvals.store import InMemoryApprovalStore, canonical_config_hash

# ---------------------------------------------------------------------------
# Adapters / agents / manifests — minimal stand-ins
# ---------------------------------------------------------------------------


class _RecordingAdapter:
    """Adapter whose ``poll`` / ``mark_resolved`` return one scripted result
    for every call — fine for single-row-batch tests."""

    ConfigSchema = EmptyConfig
    OptionsSchema = EmptyOptions

    def __init__(
        self,
        *,
        poll_result: ApprovalPollResult | None = None,
        poll_exc: Exception | None = None,
        mark_exc: Exception | None = None,
    ) -> None:
        self.poll_calls = 0
        self.mark_calls = 0
        self._poll_result = poll_result or ApprovalPollResult.pending()
        self._poll_exc = poll_exc
        self._mark_exc = mark_exc

    async def poll(
        self,
        handle: dict,
        approval_id: str,
        *,
        config: Any,
        options: Any,
        allowed: AuthorizedApprovers,
        on_unauthorized: Any = None,
    ) -> ApprovalPollResult:
        self.poll_calls += 1
        if self._poll_exc is not None:
            raise self._poll_exc
        return self._poll_result

    async def mark_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: Any,
        options: Any,
    ) -> None:
        self.mark_calls += 1
        if self._mark_exc is not None:
            raise self._mark_exc


class _ScriptedAdapter:
    """Adapter whose ``poll`` result is scripted PER approval_id — needed for
    multi-row-batch tests where members must resolve independently."""

    ConfigSchema = EmptyConfig
    OptionsSchema = EmptyOptions

    def __init__(
        self,
        results: dict[str, ApprovalPollResult] | None = None,
        *,
        default: ApprovalPollResult | None = None,
    ) -> None:
        self._results = results or {}
        self._default = default or ApprovalPollResult.pending()
        self.poll_calls: list[str] = []
        self.mark_calls: list[dict] = []

    async def poll(
        self,
        handle: dict,
        approval_id: str,
        *,
        config: Any,
        options: Any,
        allowed: AuthorizedApprovers,
        on_unauthorized: Any = None,
    ) -> ApprovalPollResult:
        self.poll_calls.append(approval_id)
        return self._results.get(approval_id, self._default)

    async def mark_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: Any,
        options: Any,
    ) -> None:
        self.mark_calls.append(handle)


class _StubState:
    def __init__(self, *, next_=(), interrupts=(), values=None) -> None:
        self.next = next_
        self.interrupts = interrupts
        self.values = values or {}


class _AgentLive:
    """Agent with a live interrupt — astream drains cleanly with no extra pause."""

    def __init__(
        self,
        *,
        astream_exc: Exception | None = None,
        final_messages: list | None = None,
    ) -> None:
        self.astream_called = False
        self.astream_args: tuple = ()
        self._exc = astream_exc
        self._final_messages = final_messages or []
        self._aget_calls = 0

    async def aget_state(self, _config: dict) -> _StubState:
        self._aget_calls += 1
        if self._aget_calls == 1:
            return _StubState(next_=("agent",), interrupts=("__interrupt__",))
        # Final state read after astream
        return _StubState(
            next_=(),
            interrupts=(),
            values={"messages": self._final_messages},
        )

    async def astream(self, *args: Any, **kwargs: Any):
        self.astream_called = True
        self.astream_args = args
        if self._exc is not None:
            raise self._exc
        for _ in ():  # never yields — drain completes immediately
            yield _  # pragma: no cover


# ---------------------------------------------------------------------------
# Manifest doubles for hooks + approval-wait timeout
# ---------------------------------------------------------------------------


class _ToolPolicy:
    """Double of :class:`ConfirmationPolicy` exposing only the fields the
    resume phase reads."""

    def __init__(self, approval_timeout: float | None, on_approval_timeout: str = "deny") -> None:
        self.approval_timeout = approval_timeout
        self.on_approval_timeout = on_approval_timeout


class _AgentManifest:
    """Double of :class:`~abt.artifacts.models.AgentResource` exposing only the
    fields ``drift.py``/``finalize.py`` read, keyed directly by
    ``row.workflow_name`` in ``_Manifest.agents`` (the dispatch-scope name is
    always an agent name)."""

    def __init__(self, tool_confirmations: dict | None = None) -> None:
        self.tool_confirmations = tool_confirmations or {}


class _Manifest:
    def __init__(
        self,
        *,
        agents: dict | None = None,
    ) -> None:
        self.agents = agents or {}


# ---------------------------------------------------------------------------
# Row + resource helpers
# ---------------------------------------------------------------------------

_UNSET = object()


def _row(
    *,
    approval_id: str = "ap_1",
    interrupt_id: str = "int_1",
    tool_call_id: str | None = None,
    handle: Any = _UNSET,
    config_hash: str | None = None,
    created_at: datetime | None = None,
    workflow_name: str = "wf_test",
    tool_name: str = "noop_tool",
    resource_name: str = "slack_default",
) -> Approval:
    cfg_dict = EmptyConfig().model_dump()
    handle_value: dict | None = {"ts": approval_id, "channel": "C1"} if handle is _UNSET else handle
    return Approval(
        approval_id=approval_id,
        thread_id="thr_test",
        workflow_name=workflow_name,
        interrupt_id=interrupt_id,
        tool_call_id=tool_call_id or f"tc_{approval_id}",
        tool_name=tool_name,
        resource_name=resource_name,
        resource_type="slack",
        status=ApprovalStatus.pending,
        handle=handle_value,
        config_nonsecret_json="{}",
        config_hash=config_hash if config_hash is not None else canonical_config_hash(cfg_dict),
        prompt_index=0,
        created_at=created_at or datetime.now(tz=UTC),
    )


def _batch(n: int, *, interrupt_id: str = "int_1", **overrides: Any) -> list[Approval]:
    return [_row(approval_id=f"ap_{i + 1}", interrupt_id=interrupt_id, **overrides) for i in range(n)]


def _seed(store: InMemoryApprovalStore, rows: list[Approval]) -> None:
    for r in rows:
        store.create(r)


def _resolved(adapter: Any = None) -> ResolvedApprovalResource:
    a = adapter or _RecordingAdapter()
    return ResolvedApprovalResource(
        name="slack_default",
        type="slack",
        adapter_cls=lambda: a,
        config=EmptyConfig(),
        options=EmptyOptions(),
        allowed_approvers=AuthorizedApprovers(users=["U_ALICE"]),
    )


# ---------------------------------------------------------------------------
# run_resume_phase — top-level orchestration
# ---------------------------------------------------------------------------


class TestRunResumePhase:
    @pytest.mark.asyncio
    async def test_lease_busy_short_circuits(self) -> None:
        """F20: a second concurrent dispatch must not poll providers."""
        store = InMemoryApprovalStore()
        assert store.acquire_thread_lease("thr_test", "other_owner")

        result = await run_resume_phase(
            thread_id="thr_test",
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": _resolved()},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            dispatch_id="me",
        )
        assert result.outcome == ResumeOutcome.SKIPPED_LEASE_BUSY

    @pytest.mark.asyncio
    async def test_no_pending_rows_returns_nothing_pending(self) -> None:
        store = InMemoryApprovalStore()
        result = await run_resume_phase(
            thread_id="thr_test",
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": _resolved()},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
        )
        assert result.outcome == ResumeOutcome.NOTHING_PENDING
        assert result.resumed_count == 0
        assert result.still_pending_count == 0

    @pytest.mark.asyncio
    async def test_releases_lease_in_finally_even_if_processing_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """If the per-batch processor raises, the lease must be released so a
        retry on the next dispatch is not blocked forever."""
        store = InMemoryApprovalStore()
        store.create(_row(approval_id="ap_x"))

        async def _boom(**_: Any) -> None:
            raise RuntimeError("simulated processor crash")

        monkeypatch.setattr("abt.infra.approvals.resume.orchestrator._process_one_batch", _boom)

        with pytest.raises(RuntimeError, match="simulated processor crash"):
            await run_resume_phase(
                thread_id="thr_test",
                agent=_AgentLive(),
                store=store,
                resource_by_name={"slack_default": _resolved()},
                checkpoint_configurable={"thread_id": "thr_test"},
                manifest=None,
                dispatch_id="me",
            )
        assert store.acquire_thread_lease("thr_test", "next_dispatch")

    @pytest.mark.asyncio
    async def test_lease_is_renewed_while_a_batch_runs_longer_than_its_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A resumed agent turn can outlast the lease TTL; without renewal a concurrent
        dispatch would take the lease and resume the same thread twice."""
        store = InMemoryApprovalStore()
        store.create(_row(approval_id="ap_x"))
        renewals: list[str] = []
        real_renew = store.renew_thread_lease

        def _renew(thread_id: str, owner: str, ttl_seconds: int = 300) -> bool:
            renewals.append(owner)
            return real_renew(thread_id, owner, ttl_seconds=ttl_seconds)

        monkeypatch.setattr(store, "renew_thread_lease", _renew)
        monkeypatch.setattr("abt.infra.approvals.resume.orchestrator._lease_renew_interval", lambda ttl: 0.01)

        async def _slow(**_: Any) -> None:
            await asyncio.sleep(0.1)

        monkeypatch.setattr("abt.infra.approvals.resume.orchestrator._process_one_batch", _slow)

        await run_resume_phase(
            thread_id="thr_test",
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": _resolved()},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            dispatch_id="me",
        )

        assert len(renewals) >= 2
        assert set(renewals) == {"me"}
        count = len(renewals)
        await asyncio.sleep(0.05)
        assert len(renewals) == count  # renewal stops with the phase
        assert store.acquire_thread_lease("thr_test", "next_dispatch")

    @pytest.mark.asyncio
    async def test_single_row_batch_decided_resumes_and_returns_resumed_outcome(self) -> None:
        store = InMemoryApprovalStore()
        store.create(_row())
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"))
        result = await run_resume_phase(
            thread_id="thr_test",
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
        )
        assert result.outcome == ResumeOutcome.RESUMED
        assert result.resumed_count == 1
        assert adapter.poll_calls == 1
        assert adapter.mark_calls == 1

    @pytest.mark.asyncio
    async def test_decision_forced_by_operator_is_replayed_without_polling_the_provider(self) -> None:
        store = InMemoryApprovalStore()
        store.create(_row())
        store.record_decision("ap_1", ApprovalDecision.denied, "operator@example.com")
        adapter = _RecordingAdapter()  # would stay pending if it were polled
        agent = _AgentLive()
        result = await run_resume_phase(
            thread_id="thr_test",
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
        )
        assert result.outcome == ResumeOutcome.RESUMED
        assert adapter.poll_calls == 0
        assert adapter.mark_calls == 1
        (decision,) = agent.astream_args[0].resume["decisions"]
        assert decision["type"] == "reject"
        assert "operator@example.com" in decision["message"]
        assert store.get("ap_1").status == ApprovalStatus.resolved

    @pytest.mark.asyncio
    async def test_two_row_batch_end_to_end_resumes_once(self) -> None:
        """The single most important new invariant: two rows sharing one
        ``interrupt_id`` resume via exactly ONE ``astream`` call, not two."""
        store = InMemoryApprovalStore()
        rows = _batch(2)
        _seed(store, rows)
        adapter = _ScriptedAdapter(
            {
                "ap_1": ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"),
                "ap_2": ApprovalPollResult.decided(approved=False, decided_by="U_ALICE"),
            }
        )
        agent = _AgentLive()

        result = await run_resume_phase(
            thread_id="thr_test",
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
        )
        assert result.outcome == ResumeOutcome.RESUMED
        assert result.resumed_count == 2
        assert set(adapter.poll_calls) == {"ap_1", "ap_2"}
        assert len(adapter.mark_calls) == 2
        # Exactly one astream call resumed the WHOLE batch.
        assert agent.astream_called is True
        cmd = agent.astream_args[0]
        decisions = cmd.resume["decisions"]
        assert len(decisions) == 2
        assert decisions[0]["type"] == "approve"
        assert decisions[1]["type"] == "reject"

    @pytest.mark.asyncio
    async def test_rows_with_empty_interrupt_id_do_not_coalesce_into_one_batch(self) -> None:
        """Pre-migration rows default ``interrupt_id`` to "" — two such rows
        must resume independently (one ``astream`` each), not get grouped
        into a single bogus batch under the shared key ""."""

        class _AgentAlwaysLive:
            """Every ``aget_state`` call reports a live interrupt — needed so
            each of the two independent batches passes its own F5 precheck."""

            def __init__(self) -> None:
                self.astream_calls: list[Any] = []

            async def aget_state(self, _config: dict) -> _StubState:
                return _StubState(next_=("agent",), interrupts=("__interrupt__",))

            async def astream(self, *args: Any, **kwargs: Any):
                self.astream_calls.append(args[0])
                for _ in ():
                    yield _  # pragma: no cover

        store = InMemoryApprovalStore()
        rows = [
            _row(approval_id="ap_1", interrupt_id="", tool_call_id="tc_1"),
            _row(approval_id="ap_2", interrupt_id="", tool_call_id="tc_2"),
        ]
        _seed(store, rows)
        adapter = _ScriptedAdapter(
            {
                "ap_1": ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"),
                "ap_2": ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"),
            }
        )
        agent = _AgentAlwaysLive()

        result = await run_resume_phase(
            thread_id="thr_test",
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
        )
        assert result.outcome == ResumeOutcome.RESUMED
        assert result.resumed_count == 2
        # Two separate batches → two separate resumes, each with ONE decision.
        assert len(agent.astream_calls) == 2
        assert all(len(cmd.resume["decisions"]) == 1 for cmd in agent.astream_calls)


# ---------------------------------------------------------------------------
# _process_one_batch — branch-by-branch
# ---------------------------------------------------------------------------


class TestProcessOneBatch:
    @pytest.mark.asyncio
    async def test_resource_missing_fail_closes_without_blocking_batch_siblings(self) -> None:
        store = InMemoryApprovalStore()
        row_a = _row(approval_id="ap_1", resource_name="slack_default")
        row_b = _row(approval_id="ap_2", resource_name="missing_resource")
        _seed(store, [row_a, row_b])
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row_a, row_b],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},  # row_b's resource absent
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            resume_result=result,
        )
        assert any("not found" in e for e in result.errors)
        # The broken sibling didn't wedge the healthy one — both resolved, batch resumed.
        assert store.get(row_a.approval_id).status == ApprovalStatus.resolved
        assert store.get(row_a.approval_id).decision == ApprovalDecision.approved
        assert store.get(row_b.approval_id).status == ApprovalStatus.resolved
        assert store.get(row_b.approval_id).decision == ApprovalDecision.denied
        assert agent.astream_called is True

    @pytest.mark.asyncio
    async def test_config_drift_fail_closed_does_not_block_batch_siblings(self) -> None:
        """F24: a drifted row is marked ``expired`` immediately (synchronous,
        ahead of ``_finalize_batch``'s CAS) — the healthy sibling still
        resolves and the batch still resumes; the drifted row's OWN decision
        (denied) is folded into the single resume call.
        """
        store = InMemoryApprovalStore()
        drifted = _row(approval_id="ap_1", config_hash="deadbeef" * 8)  # mismatch with EmptyConfig
        healthy = _row(approval_id="ap_2")
        _seed(store, [drifted, healthy])
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[drifted, healthy],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            resume_result=result,
        )
        assert any("config drift" in e for e in result.errors)
        # Drifted row: fail-closed to `expired` (not `resolved` — mark_expired
        # ran ahead of finalize's CAS; finalize tolerates the CAS loss here).
        assert store.get(drifted.approval_id).status == ApprovalStatus.expired
        # Healthy sibling still resolved normally, batch still resumed once.
        assert store.get(healthy.approval_id).status == ApprovalStatus.resolved
        assert store.get(healthy.approval_id).decision == ApprovalDecision.approved
        assert agent.astream_called is True

    @pytest.mark.asyncio
    async def test_handle_recovery_exceeded_fail_closed_does_not_block_batch_siblings(self) -> None:
        """P3: a row stuck with ``handle=None`` past the recovery window is
        marked ``failed`` immediately — same non-blocking-siblings shape as
        config drift."""
        store = InMemoryApprovalStore()
        stale = _row(approval_id="ap_1", handle=None, created_at=datetime.now(tz=UTC) - timedelta(hours=2))
        healthy = _row(approval_id="ap_2")
        _seed(store, [stale, healthy])
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[stale, healthy],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            resume_result=result,
        )
        assert store.get(stale.approval_id).status == ApprovalStatus.failed
        assert store.get(healthy.approval_id).status == ApprovalStatus.resolved
        assert store.get(healthy.approval_id).decision == ApprovalDecision.approved
        assert agent.astream_called is True

    @pytest.mark.asyncio
    async def test_handle_none_within_recovery_window_keeps_batch_pending(self) -> None:
        store = InMemoryApprovalStore()
        row = _row(handle=None)
        store.create(row)
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        adapter = _RecordingAdapter()
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={},
            manifest=None,
            resume_result=result,
        )
        assert result.still_pending_count == 1
        assert adapter.poll_calls == 0
        assert agent.astream_called is False

    @pytest.mark.asyncio
    async def test_poll_exception_keeps_batch_pending_not_finalized(self) -> None:
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        adapter = _RecordingAdapter(poll_exc=RuntimeError("provider 503"))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={},
            manifest=None,
            resume_result=result,
        )
        assert result.still_pending_count == 1
        assert agent.astream_called is False

    @pytest.mark.asyncio
    async def test_poll_pending_keeps_batch_pending(self) -> None:
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.pending())
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={},
            manifest=None,
            resume_result=result,
        )
        assert result.still_pending_count == 1
        assert adapter.poll_calls == 1
        assert agent.astream_called is False

    @pytest.mark.asyncio
    async def test_partial_batch_decisions_do_not_resume_until_all_members_decided(self) -> None:
        """Core new-behavior test: one decided member must NOT resolve/resume
        until every batch member has a decision."""
        store = InMemoryApprovalStore()
        row_a, row_b = _batch(2)
        _seed(store, [row_a, row_b])
        adapter = _ScriptedAdapter(
            {"ap_1": ApprovalPollResult.decided(approved=True, decided_by="U_ALICE")},
            default=ApprovalPollResult.pending(),
        )
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row_a, row_b],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            resume_result=result,
        )
        # Row A has a real decision but is WITHHELD — batch isn't finalized yet.
        assert store.get(row_a.approval_id).status == ApprovalStatus.pending
        assert store.get(row_b.approval_id).status == ApprovalStatus.pending
        assert result.still_pending_count == 1
        assert agent.astream_called is False

        # Second dispatch: row B now decides too — batch resolves and resumes once.
        adapter2 = _ScriptedAdapter(
            {
                "ap_1": ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"),
                "ap_2": ApprovalPollResult.decided(approved=True, decided_by="U_ALICE"),
            }
        )
        result2 = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent2 = _AgentLive()
        await _process_one_batch(
            rows=[row_a, row_b],
            agent=agent2,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter2)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=None,
            resume_result=result2,
        )
        assert store.get(row_a.approval_id).status == ApprovalStatus.resolved
        assert store.get(row_b.approval_id).status == ApprovalStatus.resolved
        assert agent2.astream_called is True

    @pytest.mark.asyncio
    async def test_batch_timeout_shared_clock_min_of_members_different_actions(self) -> None:
        old = datetime.now(tz=UTC) - timedelta(seconds=2)
        row_a = _row(approval_id="ap_1", tool_name="tool_a", created_at=old)
        row_b = _row(approval_id="ap_2", tool_name="tool_b", created_at=old)
        store = InMemoryApprovalStore()
        _seed(store, [row_a, row_b])
        manifest = _Manifest(
            agents={
                "wf_test": _AgentManifest(
                    {
                        "tool_a": _ToolPolicy(approval_timeout=1, on_approval_timeout="deny"),
                        "tool_b": _ToolPolicy(approval_timeout=100, on_approval_timeout="approve"),
                    }
                )
            },
        )
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.pending())
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row_a, row_b],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=manifest,
            resume_result=result,
        )
        stored_a = store.get(row_a.approval_id)
        stored_b = store.get(row_b.approval_id)
        assert stored_a.decision == ApprovalDecision.denied
        assert stored_a.decided_by == "abt://timeout"
        assert stored_b.decision == ApprovalDecision.approved
        assert stored_b.decided_by == "abt://timeout"
        assert agent.astream_called is True

    @pytest.mark.asyncio
    async def test_timeout_never_approves_while_the_own_identity_is_unresolved(self) -> None:
        old = datetime.now(tz=UTC) - timedelta(seconds=2)
        row = _row(approval_id="ap_1", tool_name="tool_a", created_at=old)
        store = InMemoryApprovalStore()
        _seed(store, [row])
        manifest = _Manifest(
            agents={
                "wf_test": _AgentManifest({"tool_a": _ToolPolicy(approval_timeout=1, on_approval_timeout="approve")})
            },
        )
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.pending(reason=OWN_IDENTITY_UNRESOLVED))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _process_one_batch(
            rows=[row],
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=manifest,
            resume_result=result,
        )
        stored = store.get(row.approval_id)
        assert stored.decision == ApprovalDecision.denied
        assert stored.decided_by == "abt://timeout"

    @pytest.mark.asyncio
    async def test_slow_own_identity_lookup_plus_approve_on_timeout_is_denied(self) -> None:
        from pydantic import BaseModel

        from abt.infra.approvals.external_approval import BaseExternalApproval

        class _SlowOwnIdentity(BaseExternalApproval):
            ConfigSchema = EmptyConfig
            OptionsSchema = EmptyOptions
            adapter_timeout_seconds = 0.05

            async def post(self, *a: Any, **k: Any) -> dict:
                return {}

            async def fetch_decision(
                self, handle: dict, *, config: BaseModel, options: BaseModel
            ) -> ApprovalPollResult:
                return ApprovalPollResult.decided(True, "U_ALICE")

            async def update_resolved(self, *a: Any, **k: Any) -> None:
                return None

            async def own_identities(self, *, config: BaseModel, options: BaseModel) -> set[str]:
                await asyncio.sleep(1.0)
                return {"U_BOT"}

        old = datetime.now(tz=UTC) - timedelta(seconds=2)
        row = _row(approval_id="ap_1", tool_name="tool_a", created_at=old)
        store = InMemoryApprovalStore()
        _seed(store, [row])
        manifest = _Manifest(
            agents={
                "wf_test": _AgentManifest({"tool_a": _ToolPolicy(approval_timeout=1, on_approval_timeout="approve")})
            },
        )
        resolved = ResolvedApprovalResource(
            name="slack_default",
            type="slack",
            adapter_cls=_SlowOwnIdentity,
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed_approvers=AuthorizedApprovers(users=["U_ALICE"]),
        )
        await _process_one_batch(
            rows=[row],
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": resolved},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=manifest,
            resume_result=ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING),
        )
        assert store.get(row.approval_id).decision == ApprovalDecision.denied

    @pytest.mark.asyncio
    async def test_unresolved_own_identity_is_reported_in_the_resume_result(self) -> None:
        row = _row(approval_id="ap_1", tool_name="tool_a", created_at=datetime.now(tz=UTC))
        store = InMemoryApprovalStore()
        _seed(store, [row])
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.pending(reason=OWN_IDENTITY_UNRESOLVED))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _process_one_batch(
            rows=[row],
            agent=_AgentLive(),
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=_Manifest(agents={}),
            resume_result=result,
        )
        assert result.still_pending_count == 1
        assert len(result.errors) == 1
        assert "ap_1" in result.errors[0]
        assert "own identity" in result.errors[0]

    @pytest.mark.asyncio
    async def test_batch_timeout_does_not_fire_before_shared_min_elapses(self) -> None:
        recent = datetime.now(tz=UTC)
        row_a = _row(approval_id="ap_1", tool_name="tool_a", created_at=recent)
        row_b = _row(approval_id="ap_2", tool_name="tool_b", created_at=recent)
        store = InMemoryApprovalStore()
        _seed(store, [row_a, row_b])
        manifest = _Manifest(
            agents={
                "wf_test": _AgentManifest(
                    {
                        "tool_a": _ToolPolicy(approval_timeout=60),
                        "tool_b": _ToolPolicy(approval_timeout=100),
                    }
                )
            },
        )
        adapter = _RecordingAdapter(poll_result=ApprovalPollResult.pending())
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
        agent = _AgentLive()

        await _process_one_batch(
            rows=[row_a, row_b],
            agent=agent,
            store=store,
            resource_by_name={"slack_default": _resolved(adapter)},
            checkpoint_configurable={"thread_id": "thr_test"},
            manifest=manifest,
            resume_result=result,
        )
        assert store.get(row_a.approval_id).status == ApprovalStatus.pending
        assert store.get(row_b.approval_id).status == ApprovalStatus.pending
        assert agent.astream_called is False


# ---------------------------------------------------------------------------
# _finalize_batch — happy path + CAS-lost + GraphInterrupt
# ---------------------------------------------------------------------------


class TestFinalizeBatch:
    @pytest.mark.asyncio
    async def test_happy_path_single_row_batch_resumes_and_captures_final_text(self) -> None:
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)

        class _Msg:
            def __init__(self, content: str) -> None:
                self.content = content
                self.tool_calls = None

        agent = _AgentLive(final_messages=[_Msg("All done!")])
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row],
            decisions={row.tool_call_id: ApprovalDecision.approved},
            decided_by_map={row.tool_call_id: "U_ALICE"},
            reasons={},
            agent=agent,
            store=store,
            resolved_by_row={row.approval_id: _resolved(adapter)},
            adapter_by_row={row.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert agent.astream_called is True
        assert result.resumed_count == 1
        assert result.resumed_output_texts == ["All done!"]
        assert result.max_resumed_prompt_index == 0
        assert adapter.mark_calls == 1
        assert store.get(row.approval_id).decision == ApprovalDecision.approved

    @pytest.mark.asyncio
    async def test_happy_path_multi_row_batch_preserves_row_order_and_aggregates_result(self) -> None:
        rows = [
            _row(approval_id="ap_1", tool_call_id="tc_1"),
            _row(approval_id="ap_2", tool_call_id="tc_2"),
            _row(approval_id="ap_3", tool_call_id="tc_3"),
        ]
        rows[0] = rows[0].model_copy(update={"prompt_index": 2})
        rows[1] = rows[1].model_copy(update={"prompt_index": 0})
        rows[2] = rows[2].model_copy(update={"prompt_index": 1})
        store = InMemoryApprovalStore()
        _seed(store, rows)
        agent = _AgentLive()
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=rows,
            decisions={
                "tc_1": ApprovalDecision.approved,
                "tc_2": ApprovalDecision.denied,
                "tc_3": ApprovalDecision.approved,
            },
            decided_by_map={"tc_1": "U_A", "tc_2": "U_B", "tc_3": "U_C"},
            reasons={},
            agent=agent,
            store=store,
            resolved_by_row={r.approval_id: _resolved(adapter) for r in rows},
            adapter_by_row={r.approval_id: adapter for r in rows},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        cmd = agent.astream_args[0]
        decisions = cmd.resume["decisions"]
        assert [d["type"] for d in decisions] == ["approve", "reject", "approve"]
        assert result.resumed_count == 3
        # max() over all rows' prompt_index, not just the last row's.
        assert result.max_resumed_prompt_index == 2

    @pytest.mark.asyncio
    async def test_cas_lost_for_one_row_aborts_whole_batch_no_resume(self) -> None:
        """A genuine concurrent-dispatch race (row already ``resolved``, not
        one of our own fail-closed statuses) must abort the WHOLE batch."""
        store = InMemoryApprovalStore()
        row_a = _row(approval_id="ap_1", tool_call_id="tc_1")
        row_b = _row(approval_id="ap_2", tool_call_id="tc_2")
        _seed(store, [row_a, row_b])
        store.update_decision(row_a.approval_id, ApprovalDecision.approved, "U_OTHER")

        agent = _AgentLive()
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row_a, row_b],
            decisions={"tc_1": ApprovalDecision.denied, "tc_2": ApprovalDecision.approved},
            decided_by_map={"tc_1": "U_LATE", "tc_2": "U_LATE"},
            reasons={},
            agent=agent,
            store=store,
            resolved_by_row={row_a.approval_id: _resolved(adapter), row_b.approval_id: _resolved(adapter)},
            adapter_by_row={row_a.approval_id: adapter, row_b.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert agent.astream_called is False
        assert adapter.mark_calls == 0
        assert store.get(row_a.approval_id).decided_by == "U_OTHER"
        assert store.get(row_b.approval_id).status == ApprovalStatus.pending

    @pytest.mark.asyncio
    async def test_every_row_already_fail_closed_still_resumes_without_crashing(self) -> None:
        """Regression: if EVERY row in the batch was already moved to a
        terminal fail-closed status (e.g. config drift) before this function
        runs, ``won_rows`` is empty. The graph must still resume (every row
        still has a decision folded into ``lc_decisions``) and
        ``max_resumed_prompt_index`` must be computed from ``rows``, not
        ``won_rows`` — else ``max()`` on an empty sequence raises and the
        resume coordinator's turn-skipping never advances."""
        store = InMemoryApprovalStore()
        row_a = _row(approval_id="ap_1", tool_call_id="tc_1")
        row_b = _row(approval_id="ap_2", tool_call_id="tc_2")
        row_a = row_a.model_copy(update={"prompt_index": 3})
        row_b = row_b.model_copy(update={"prompt_index": 3})
        _seed(store, [row_a, row_b])
        # Both rows already terminally fail-closed (as config-drift/handle-
        # recovery would do) ahead of _finalize_batch's CAS loop.
        store.mark_expired(row_a.approval_id)
        store.mark_failed(row_b.approval_id)

        agent = _AgentLive()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row_a, row_b],
            decisions={"tc_1": ApprovalDecision.denied, "tc_2": ApprovalDecision.denied},
            decided_by_map={"tc_1": "abt://system", "tc_2": "abt://system"},
            reasons={"tc_1": "config_drift", "tc_2": "approval_infra_failed:missing_handle"},
            agent=agent,
            store=store,
            resolved_by_row={},
            adapter_by_row={},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert agent.astream_called is True
        cmd = agent.astream_args[0]
        assert [d["type"] for d in cmd.resume["decisions"]] == ["reject", "reject"]
        assert result.resumed_count == 0  # no row was newly CAS'd — both were already terminal
        assert result.max_resumed_prompt_index == 3  # still advances turn-skipping

    @pytest.mark.asyncio
    async def test_fail_closed_row_with_no_resolved_resource_is_tolerated(self) -> None:
        """A row absent from ``resolved_by_row``/``adapter_by_row`` (what
        ``_process_one_batch`` produces for a resource-not-found fail-closed
        row) must not crash finalize — handlers still fire with
        ``resolved=None``, ``mark_resolved`` is simply skipped for it."""
        store = InMemoryApprovalStore()
        row_a = _row(approval_id="ap_1", tool_call_id="tc_1")
        row_b = _row(approval_id="ap_2", tool_call_id="tc_2", resource_name="missing")
        _seed(store, [row_a, row_b])
        agent = _AgentLive()
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row_a, row_b],
            decisions={"tc_1": ApprovalDecision.approved, "tc_2": ApprovalDecision.denied},
            decided_by_map={"tc_1": "U_A", "tc_2": "abt://system"},
            reasons={"tc_2": "approval_resource_not_found"},
            agent=agent,
            store=store,
            resolved_by_row={row_a.approval_id: _resolved(adapter)},  # row_b absent
            adapter_by_row={row_a.approval_id: adapter},  # row_b absent
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert adapter.mark_calls == 1  # only row_a's adapter was called
        assert store.get(row_a.approval_id).status == ApprovalStatus.resolved
        assert store.get(row_b.approval_id).status == ApprovalStatus.resolved
        assert agent.astream_called is True

    @pytest.mark.asyncio
    async def test_graph_interrupt_during_resume_is_not_an_error(self) -> None:
        try:
            from langgraph.errors import GraphInterrupt
        except ImportError:
            pytest.skip("langgraph not installed")

        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        agent = _AgentLive(astream_exc=GraphInterrupt())
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row],
            decisions={row.tool_call_id: ApprovalDecision.approved},
            decided_by_map={row.tool_call_id: "U_ALICE"},
            reasons={},
            agent=agent,
            store=store,
            resolved_by_row={row.approval_id: _resolved(adapter)},
            adapter_by_row={row.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert result.resumed_count == 1
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_generic_astream_error_records_error_and_skips_text_capture(self) -> None:
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        agent = _AgentLive(astream_exc=RuntimeError("graph blew up"))
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row],
            decisions={row.tool_call_id: ApprovalDecision.approved},
            decided_by_map={row.tool_call_id: "U_ALICE"},
            reasons={},
            agent=agent,
            store=store,
            resolved_by_row={row.approval_id: _resolved(adapter)},
            adapter_by_row={row.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert result.resumed_count == 0
        assert any("graph resume error" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_reason_falls_back_to_decided_by_when_no_explicit_reason(self) -> None:
        """No entry in ``reasons`` → falls back to ``f"decided by {decided_by}"``
        using the RAW id — no adapter formatting call happens at this layer."""
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        agent = _AgentLive()
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row],
            decisions={row.tool_call_id: ApprovalDecision.denied},
            decided_by_map={row.tool_call_id: "U0MOCK00001"},
            reasons={},
            agent=agent,
            store=store,
            resolved_by_row={row.approval_id: _resolved(adapter)},
            adapter_by_row={row.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        cmd = agent.astream_args[0]
        assert cmd.resume["decisions"][0]["message"] == "decided by U0MOCK00001"

    @pytest.mark.asyncio
    async def test_explicit_reason_is_preserved_verbatim(self) -> None:
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        agent = _AgentLive()
        adapter = _RecordingAdapter()
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row],
            decisions={row.tool_call_id: ApprovalDecision.denied},
            decided_by_map={row.tool_call_id: "U_ALICE"},
            reasons={row.tool_call_id: "config_drift"},
            agent=agent,
            store=store,
            resolved_by_row={row.approval_id: _resolved(adapter)},
            adapter_by_row={row.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        cmd = agent.astream_args[0]
        assert cmd.resume["decisions"][0]["message"] == "config_drift"

    @pytest.mark.asyncio
    async def test_mark_resolved_failure_is_swallowed(self) -> None:
        store = InMemoryApprovalStore()
        row = _row()
        store.create(row)
        adapter = _RecordingAdapter(mark_exc=RuntimeError("slack 5xx"))
        result = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

        await _finalize_batch(
            rows=[row],
            decisions={row.tool_call_id: ApprovalDecision.approved},
            decided_by_map={row.tool_call_id: "U_ALICE"},
            reasons={},
            agent=_AgentLive(),
            store=store,
            resolved_by_row={row.approval_id: _resolved(adapter)},
            adapter_by_row={row.approval_id: adapter},
            checkpoint_configurable={"thread_id": "thr_test"},
            resume_result=result,
        )
        assert result.resumed_count == 1


# ---------------------------------------------------------------------------


class TestDriftHelpers:
    def test_returns_none_when_manifest_missing(self) -> None:
        assert get_approval_wait_timeout(_row(), None) is None

    def test_returns_none_when_workflow_missing(self) -> None:
        assert get_approval_wait_timeout(_row(), _Manifest(agents={})) is None

    def test_returns_none_when_agent_missing(self) -> None:
        m = _Manifest(agents={})
        assert get_approval_wait_timeout(_row(), m) is None

    def test_returns_none_when_tool_not_in_confirmations(self) -> None:
        m = _Manifest(agents={"wf_test": _AgentManifest({})})
        assert get_approval_wait_timeout(_row(), m) is None

    def test_returns_configured_timeout(self) -> None:
        m = _Manifest(
            agents={"wf_test": _AgentManifest({"noop_tool": _ToolPolicy(approval_timeout=42.5)})},
        )
        assert get_approval_wait_timeout(_row(), m) == 42.5

    def test_returns_none_when_policy_has_no_timeout_attr(self) -> None:
        class _NoTimeoutPolicy:
            pass

        m = _Manifest(
            agents={"wf_test": _AgentManifest({"noop_tool": _NoTimeoutPolicy()})},
        )
        assert get_approval_wait_timeout(_row(), m) is None

    def test_get_approval_timeout_action_defaults_to_deny_without_policy(self) -> None:
        assert get_approval_timeout_action(_row(), None) == "deny"

    def test_get_approval_timeout_action_reads_policy_value(self) -> None:
        m = _Manifest(
            agents={
                "wf_test": _AgentManifest({"noop_tool": _ToolPolicy(approval_timeout=5, on_approval_timeout="approve")})
            },
        )
        assert get_approval_timeout_action(_row(), m) == "approve"

    def test_get_batch_wait_timeout_returns_min_of_finite_members(self) -> None:
        rows = [
            _row(approval_id="ap_1", tool_name="t1"),
            _row(approval_id="ap_2", tool_name="t2"),
            _row(approval_id="ap_3", tool_name="t3"),
        ]
        m = _Manifest(
            agents={
                "wf_test": _AgentManifest(
                    {
                        "t1": _ToolPolicy(approval_timeout=50),
                        "t2": _ToolPolicy(approval_timeout=10),
                        "t3": _ToolPolicy(approval_timeout=30),
                    }
                )
            },
        )
        assert get_batch_wait_timeout(rows, m) == 10

    def test_get_batch_wait_timeout_ignores_none_members(self) -> None:
        rows = [
            _row(approval_id="ap_1", tool_name="t1"),
            _row(approval_id="ap_2", tool_name="t2"),
            _row(approval_id="ap_3", tool_name="t3"),
        ]
        m = _Manifest(
            agents={
                "wf_test": _AgentManifest(
                    {
                        "t1": _ToolPolicy(approval_timeout=None),
                        "t2": _ToolPolicy(approval_timeout=5),
                        "t3": _ToolPolicy(approval_timeout=None),
                    }
                )
            },
        )
        assert get_batch_wait_timeout(rows, m) == 5

    def test_get_batch_wait_timeout_none_when_every_member_infinite(self) -> None:
        rows = [_row(approval_id="ap_1", tool_name="t1"), _row(approval_id="ap_2", tool_name="t2")]
        m = _Manifest(
            agents={
                "wf_test": _AgentManifest(
                    {"t1": _ToolPolicy(approval_timeout=None), "t2": _ToolPolicy(approval_timeout=None)}
                )
            },
        )
        assert get_batch_wait_timeout(rows, m) is None
