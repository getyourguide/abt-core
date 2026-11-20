"""Comprehensive tests for the approval persistence layer.

Covers both the production :class:`SqliteApprovalStore` and the
:class:`InMemoryApprovalStore` test fixture so the two stay in lockstep.

Edge cases exercised here:

- CAS race semantics on ``update_decision`` (only the first call wins).
- ``mark_failed`` / ``mark_orphaned`` / ``mark_expired`` only transition from
  ``pending`` (no-op on terminal states).
- ``mark_cancelled`` accepts ``pending`` / ``orphaned`` / ``failed`` rows.
- ``list_pending_for_thread`` excludes terminal rows so a failed approval does
  not wedge the thread.
- ``acquire_thread_lease`` is atomic, self-renews for the same owner, and
  takes over expired leases.
- ``release_thread_lease`` is owner-scoped (a different owner cannot release).
- ``get_approval_store`` builds the SQLite path under ``target/approvals/``.
- ``canonical_config_hash`` is stable under key reordering.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalStatus,
)
from abt.infra.approvals.store import (
    APPROVAL_STORE_PROVIDERS,
    ApprovalStore,
    InMemoryApprovalStore,
    InMemoryApprovalStoreProvider,
    SqliteApprovalStore,
    SqliteApprovalStoreProvider,
    canonical_config_hash,
    get_approval_store,
    register_approval_store_provider,
)


def _make_row(
    *,
    approval_id: str = "ap_test",
    thread_id: str = "thr_test",
    status: ApprovalStatus = ApprovalStatus.pending,
    handle: dict | None = None,
) -> Approval:
    return Approval(
        approval_id=approval_id,
        thread_id=thread_id,
        workflow_name="wf_x",
        tool_name="some_tool",
        tool_args_hash="abc123",
        resource_name="res_default",
        resource_type="slack",
        status=status,
        handle=handle,
        config_nonsecret_json='{"k":"v"}',
        config_hash="cfghash",
        prompt_index=0,
        created_at=datetime.now(tz=UTC),
    )


@pytest.fixture
def sqlite_store(tmp_path: Path) -> SqliteApprovalStore:
    store = SqliteApprovalStore(tmp_path / "approvals.sqlite")
    yield store
    store.close()


@pytest.fixture(params=["sqlite", "memory"])
def store(request, tmp_path: Path) -> ApprovalStore:
    """Parametrised store fixture: every test runs against both backends."""
    if request.param == "sqlite":
        s = SqliteApprovalStore(tmp_path / f"{request.node.name}.sqlite")
        yield s
        s.close()
    else:
        yield InMemoryApprovalStore()


# ---------------------------------------------------------------------------
# Protocol conformance — both implementations satisfy ApprovalStore
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    def test_sqlite_satisfies_protocol(self, tmp_path: Path) -> None:
        s = SqliteApprovalStore(tmp_path / "x.sqlite")
        assert isinstance(s, ApprovalStore)

    def test_memory_satisfies_protocol(self) -> None:
        assert isinstance(InMemoryApprovalStore(), ApprovalStore)


# ---------------------------------------------------------------------------
# CRUD parity
# ---------------------------------------------------------------------------


class TestCrudParity:
    def test_create_then_get_roundtrips_all_fields(self, store: ApprovalStore) -> None:
        row = _make_row(handle={"channel": "C1", "ts": "1.0"})
        store.create(row)

        got = store.get(row.approval_id)
        assert got is not None
        assert got.approval_id == row.approval_id
        assert got.thread_id == row.thread_id
        assert got.tool_name == row.tool_name
        assert got.handle == {"channel": "C1", "ts": "1.0"}
        assert got.status == ApprovalStatus.pending
        assert got.config_nonsecret_json == '{"k":"v"}'

    def test_get_returns_none_for_unknown_id(self, store: ApprovalStore) -> None:
        assert store.get("nope") is None

    def test_create_is_idempotent(self, store: ApprovalStore) -> None:
        """Re-creating the same approval_id must be a no-op (LangGraph replay)."""
        row = _make_row()
        store.create(row)
        # Same id, different content — must not overwrite.
        modified = _make_row(handle={"changed": True})
        store.create(modified)
        got = store.get(row.approval_id)
        assert got is not None
        assert got.handle is None, "second create must not stomp the first row"

    def test_update_handle_persists_dict(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.update_handle("ap_test", {"channel": "Cnew", "ts": "9.9"})
        assert store.get("ap_test").handle == {"channel": "Cnew", "ts": "9.9"}


# ---------------------------------------------------------------------------
# CAS semantics
# ---------------------------------------------------------------------------


class TestCasSemantics:
    def test_first_decision_wins_second_is_no_op(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        won_a = store.update_decision("ap_test", ApprovalDecision.approved, "U_ALICE")
        won_b = store.update_decision("ap_test", ApprovalDecision.denied, "U_BOB")
        assert won_a is True
        assert won_b is False, "CAS must reject the second attempt"
        got = store.get("ap_test")
        assert got.status == ApprovalStatus.resolved
        assert got.decision == ApprovalDecision.approved
        assert got.decided_by == "U_ALICE"
        assert got.decided_at is not None

    def test_decision_on_unknown_id_returns_false(self, store: ApprovalStore) -> None:
        assert store.update_decision("ghost", ApprovalDecision.approved, "U") is False

    def test_record_decision_keeps_row_pending_until_resolved(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        assert store.record_decision("ap_test", ApprovalDecision.denied, "U_OP") is True
        got = store.get("ap_test")
        assert got.status == ApprovalStatus.pending
        assert (got.decision, got.decided_by) == (ApprovalDecision.denied, "U_OP")
        assert [r.approval_id for r in store.list_pending_for_thread(got.thread_id)] == ["ap_test"]
        # The resume phase's own CAS must still win afterwards.
        assert store.update_decision("ap_test", ApprovalDecision.denied, "U_OP") is True
        assert store.get("ap_test").status == ApprovalStatus.resolved

    def test_record_decision_only_once_and_only_on_pending(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        assert store.record_decision("ap_test", ApprovalDecision.denied, "U_FIRST") is True
        assert store.record_decision("ap_test", ApprovalDecision.approved, "U_SECOND") is False
        assert store.get("ap_test").decided_by == "U_FIRST"
        assert store.record_decision("ghost", ApprovalDecision.approved, "U") is False


# ---------------------------------------------------------------------------
# Lifecycle transitions
# ---------------------------------------------------------------------------


class TestLifecycleTransitions:
    def test_mark_failed_only_from_pending(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.mark_failed("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.failed

        # Idempotent: marking a failed row failed again is a no-op.
        store.mark_failed("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.failed

    def test_mark_failed_does_not_clobber_resolved(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.update_decision("ap_test", ApprovalDecision.approved, "U")
        store.mark_failed("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.resolved

    def test_mark_orphaned_only_from_pending(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.update_decision("ap_test", ApprovalDecision.approved, "U")
        store.mark_orphaned("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.resolved

    def test_mark_expired_only_from_pending(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.mark_expired("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.expired

    def test_mark_cancelled_accepts_pending(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.mark_cancelled("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.cancelled

    def test_mark_cancelled_accepts_orphaned(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.mark_orphaned("ap_test")
        store.mark_cancelled("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.cancelled

    def test_mark_cancelled_accepts_failed(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.mark_failed("ap_test")
        store.mark_cancelled("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.cancelled

    def test_mark_cancelled_does_not_touch_resolved(self, store: ApprovalStore) -> None:
        store.create(_make_row())
        store.update_decision("ap_test", ApprovalDecision.approved, "U")
        store.mark_cancelled("ap_test")
        assert store.get("ap_test").status == ApprovalStatus.resolved


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


class TestListing:
    def test_list_pending_for_thread_excludes_terminal_rows(self, store: ApprovalStore) -> None:
        store.create(_make_row(approval_id="ap_pending"))
        store.create(_make_row(approval_id="ap_failed"))
        store.create(_make_row(approval_id="ap_resolved"))
        store.create(_make_row(approval_id="ap_orphaned"))
        store.create(_make_row(approval_id="ap_cancelled"))

        store.mark_failed("ap_failed")
        store.update_decision("ap_resolved", ApprovalDecision.approved, "U")
        store.mark_orphaned("ap_orphaned")
        store.mark_cancelled("ap_cancelled")

        pending = store.list_pending_for_thread("thr_test")
        ids = {a.approval_id for a in pending}
        assert ids == {"ap_pending"}

    def test_list_for_thread_includes_all_statuses(self, store: ApprovalStore) -> None:
        store.create(_make_row(approval_id="ap1"))
        store.create(_make_row(approval_id="ap2"))
        store.update_decision("ap2", ApprovalDecision.denied, "U")
        rows = store.list_for_thread("thr_test")
        assert {r.approval_id for r in rows} == {"ap1", "ap2"}

    def test_list_for_thread_filters_out_other_threads(self, store: ApprovalStore) -> None:
        store.create(_make_row(approval_id="ap1", thread_id="thrA"))
        store.create(_make_row(approval_id="ap2", thread_id="thrB"))
        rows = store.list_for_thread("thrA")
        assert [r.approval_id for r in rows] == ["ap1"]

    def test_list_all_respects_limit(self, store: ApprovalStore) -> None:
        for i in range(5):
            row = _make_row(approval_id=f"ap_{i}", thread_id=f"thr_{i}")
            store.create(row)
        assert len(store.list_all(limit=3)) == 3
        assert len(store.list_all(limit=200)) == 5


# ---------------------------------------------------------------------------
# Thread leases (F20)
# ---------------------------------------------------------------------------


class TestThreadLeases:
    def test_acquire_returns_true_for_first_owner(self, store: ApprovalStore) -> None:
        assert store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60) is True

    def test_second_owner_is_locked_out(self, store: ApprovalStore) -> None:
        assert store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60) is True
        assert store.acquire_thread_lease("thr1", "owner_b", ttl_seconds=60) is False

    def test_same_owner_can_reacquire(self, store: ApprovalStore) -> None:
        assert store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60) is True
        # Owner re-acquiring its own lease must succeed (matches in-memory + sqlite parity).
        assert store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60) is True

    def test_release_lets_other_owner_acquire(self, store: ApprovalStore) -> None:
        store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60)
        store.release_thread_lease("thr1", "owner_a")
        assert store.acquire_thread_lease("thr1", "owner_b", ttl_seconds=60) is True

    def test_release_with_wrong_owner_is_noop(self, store: ApprovalStore) -> None:
        store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60)
        store.release_thread_lease("thr1", "owner_b")  # wrong owner
        # Lease still held by owner_a → owner_b cannot acquire.
        assert store.acquire_thread_lease("thr1", "owner_b", ttl_seconds=60) is False

    def test_renew_extends_ttl(self, store: ApprovalStore) -> None:
        store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60)
        assert store.renew_thread_lease("thr1", "owner_a", ttl_seconds=120) is True

    def test_renew_with_wrong_owner_returns_false(self, store: ApprovalStore) -> None:
        store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=60)
        assert store.renew_thread_lease("thr1", "owner_b", ttl_seconds=120) is False

    def test_renew_unknown_thread_returns_false(self, store: ApprovalStore) -> None:
        assert store.renew_thread_lease("ghost", "owner_a") is False

    def test_expired_lease_can_be_taken_over(self, store: ApprovalStore) -> None:
        # Acquire with 0s TTL so the lease is immediately stale; sleep one tick
        # to make sure the wall clock advanced past the expiry timestamp.
        assert store.acquire_thread_lease("thr1", "owner_a", ttl_seconds=0) is True
        time.sleep(0.01)
        assert store.acquire_thread_lease("thr1", "owner_b", ttl_seconds=60) is True


# ---------------------------------------------------------------------------
# SqliteApprovalStore-only — connection lifecycle and disk layout
# ---------------------------------------------------------------------------


class TestSqliteSpecific:
    def test_close_releases_connection_and_reopens_cleanly(self, tmp_path: Path) -> None:
        path = tmp_path / "store.sqlite"
        store = SqliteApprovalStore(path)
        store.create(_make_row())
        store.close()
        # Re-opening the same file must surface the previously written row.
        store2 = SqliteApprovalStore(path)
        try:
            got = store2.get("ap_test")
            assert got is not None
            assert got.tool_name == "some_tool"
        finally:
            store2.close()

    def test_close_on_unopened_store_is_safe(self, tmp_path: Path) -> None:
        # No I/O happened yet — closing should not raise.
        SqliteApprovalStore(tmp_path / "never.sqlite").close()

    def test_get_approval_store_uses_target_subdir(self, tmp_path: Path) -> None:
        store = get_approval_store(tmp_path)
        assert isinstance(store, SqliteApprovalStore)
        # Force a connection so the directory tree gets created.
        store.create(_make_row())
        assert (tmp_path / "target" / "approvals" / "approvals.sqlite").is_file()
        store.close()


# ---------------------------------------------------------------------------
# canonical_config_hash
# ---------------------------------------------------------------------------


class TestCanonicalConfigHash:
    def test_stable_under_key_reordering(self) -> None:
        a = canonical_config_hash({"a": 1, "b": 2})
        b = canonical_config_hash({"b": 2, "a": 1})
        assert a == b

    def test_changes_when_value_changes(self) -> None:
        a = canonical_config_hash({"a": 1})
        b = canonical_config_hash({"a": 2})
        assert a != b

    def test_handles_non_json_values_via_str(self) -> None:
        # datetime is not JSON-native; default=str avoids a TypeError so the
        # hash is still computable.
        h = canonical_config_hash({"when": datetime(2024, 1, 1, tzinfo=UTC)})
        assert isinstance(h, str)
        assert len(h) == 64  # sha256 hex digest


# ---------------------------------------------------------------------------
# _row_to_approval edge cases (via get/list)
# ---------------------------------------------------------------------------


class TestRowDeserialisation:
    def test_handle_none_roundtrips_as_none(self, sqlite_store: SqliteApprovalStore) -> None:
        sqlite_store.create(_make_row(handle=None))
        got = sqlite_store.get("ap_test")
        assert got is not None
        assert got.handle is None

    def test_handle_dict_roundtrips_as_dict(self, sqlite_store: SqliteApprovalStore) -> None:
        sqlite_store.create(_make_row(handle={"k": [1, 2, 3]}))
        got = sqlite_store.get("ap_test")
        assert got.handle == {"k": [1, 2, 3]}


# ---------------------------------------------------------------------------
# created_at preservation across roundtrip
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Pluggable store providers (backend-agnostic registry)
# ---------------------------------------------------------------------------


class TestApprovalStoreProviders:
    """The factory must dispatch on ``approvals.store.backend`` and expose a
    registration point for third-party backends (Postgres, DynamoDB, Bedrock).
    """

    def test_sqlite_is_the_default_backend(self, tmp_path: Path) -> None:
        store = get_approval_store(tmp_path)
        assert isinstance(store, SqliteApprovalStore)

    def test_explicit_sqlite_backend_respects_path_override(self, tmp_path: Path) -> None:
        target = tmp_path / "custom" / "ap.sqlite"
        store = get_approval_store(tmp_path, backend="sqlite", config={"path": str(target)})
        assert isinstance(store, SqliteApprovalStore)
        store.create(_make_row())
        assert target.is_file()
        store.close()

    def test_memory_backend_never_touches_disk(self, tmp_path: Path) -> None:
        store = get_approval_store(tmp_path, backend="memory", config={})
        assert isinstance(store, InMemoryApprovalStore)
        store.create(_make_row())
        # No SQLite directory should have been created.
        assert not (tmp_path / "target").exists()

    def test_abt_yaml_selects_backend(self, tmp_path: Path) -> None:
        (tmp_path / "abt.yaml").write_text(
            "approvals:\n  store:\n    backend: memory\n",
            encoding="utf-8",
        )
        store = get_approval_store(tmp_path)
        assert isinstance(store, InMemoryApprovalStore)

    def test_unknown_backend_raises_with_registered_list(self, tmp_path: Path) -> None:
        with pytest.raises(KeyError, match="registered providers"):
            get_approval_store(tmp_path, backend="does-not-exist", config={})

    def test_abt_yaml_non_dict_store_raises(self, tmp_path: Path) -> None:
        (tmp_path / "abt.yaml").write_text("approvals:\n  store: not-a-dict\n", encoding="utf-8")
        with pytest.raises(ValueError, match="approvals.store"):
            get_approval_store(tmp_path)

    def test_abt_yaml_bad_backend_type_raises(self, tmp_path: Path) -> None:
        (tmp_path / "abt.yaml").write_text(
            "approvals:\n  store:\n    backend: [sqlite]\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="approvals.store.backend"):
            get_approval_store(tmp_path)

    def test_abt_yaml_bad_config_type_raises(self, tmp_path: Path) -> None:
        (tmp_path / "abt.yaml").write_text(
            "approvals:\n  store:\n    backend: sqlite\n    config: nope\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="approvals.store.config"):
            get_approval_store(tmp_path)

    def test_register_provider_dispatches_to_new_backend(self, tmp_path: Path) -> None:
        seen: dict[str, Any] = {}

        class FakeProvider:
            @staticmethod
            def build(project_root: Path, config: dict) -> ApprovalStore:
                seen["project_root"] = project_root
                seen["config"] = config
                return InMemoryApprovalStore()

        register_approval_store_provider("fake_test_backend", FakeProvider)
        try:
            store = get_approval_store(tmp_path, backend="fake_test_backend", config={"region": "eu"})
            assert isinstance(store, InMemoryApprovalStore)
            assert seen["project_root"] == tmp_path.resolve()
            assert seen["config"] == {"region": "eu"}
        finally:
            APPROVAL_STORE_PROVIDERS.pop("fake_test_backend", None)

    def test_register_provider_rejects_duplicate_name(self) -> None:
        with pytest.raises(ValueError, match="already registered"):
            register_approval_store_provider("sqlite", SqliteApprovalStoreProvider)

    def test_builtin_providers_are_registered(self) -> None:
        assert APPROVAL_STORE_PROVIDERS["sqlite"] is SqliteApprovalStoreProvider
        assert APPROVAL_STORE_PROVIDERS["memory"] is InMemoryApprovalStoreProvider


# ---------------------------------------------------------------------------
# Optional capability protocols (P4 UnauthorizedAttemptLog, P5 PendingPromptQueue)
# ---------------------------------------------------------------------------


class TestOptionalCapabilityProtocols:
    """Built-in stores MUST implement the optional capabilities; third-party
    backends MAY opt out.  These tests lock down both the protocol-contract
    expectations AND the graceful-degradation behaviour when a store opts out.
    """

    def test_sqlite_and_memory_implement_unauthorized_attempt_log(self, store: ApprovalStore) -> None:
        from abt.infra.approvals.store import UnauthorizedAttemptLog

        assert isinstance(store, UnauthorizedAttemptLog)

    def test_sqlite_and_memory_implement_pending_prompt_queue(self, store: ApprovalStore) -> None:
        from abt.infra.approvals.store import PendingPromptQueue

        assert isinstance(store, PendingPromptQueue)

    def test_unauthorized_attempt_persists_and_lists(self, store: ApprovalStore) -> None:
        store.create(_make_row(approval_id="ap_u1"))
        store.append_unauthorized_attempt("ap_u1", "U_MALLORY", "not in allow list")
        store.append_unauthorized_attempt("ap_u1", "U_EVE", "group not resolved")
        attempts = store.list_unauthorized_attempts("ap_u1")
        assert {a.identity for a in attempts} == {"U_MALLORY", "U_EVE"}
        assert all(a.attempted_at.tzinfo is not None for a in attempts)
        assert store.list_unauthorized_attempts("ap_missing") == []

    def test_pending_prompt_enqueue_list_drain_roundtrip(self, store: ApprovalStore) -> None:
        tid = "thr_queue"
        store.enqueue_pending_prompt(tid, "first prompt", metadata={"via": "slack"})
        store.enqueue_pending_prompt(tid, "second prompt")

        listed = store.list_pending_prompts(tid)
        assert [p.prompt for p in listed] == ["first prompt", "second prompt"]
        assert listed[0].metadata == {"via": "slack"}
        # list is non-destructive
        assert len(store.list_pending_prompts(tid)) == 2

        drained = store.drain_pending_prompts(tid)
        assert [p.prompt for p in drained] == ["first prompt", "second prompt"]
        # drain is destructive & atomic
        assert store.list_pending_prompts(tid) == []
        assert store.drain_pending_prompts(tid) == []

    def test_pending_prompt_scopes_by_thread(self, store: ApprovalStore) -> None:
        store.enqueue_pending_prompt("thr_a", "a1")
        store.enqueue_pending_prompt("thr_b", "b1")
        assert [p.prompt for p in store.list_pending_prompts("thr_a")] == ["a1"]
        assert [p.prompt for p in store.list_pending_prompts("thr_b")] == ["b1"]

    def test_opt_out_backend_is_NOT_isinstance_of_capability(self) -> None:
        """A hypothetical Bedrock-AgentCore-style store that only implements
        the core ``ApprovalStore`` protocol MUST fail the ``isinstance``
        check for the optional capabilities.  Callers use this check to
        degrade to log-only / warn-only paths.
        """
        from abt.infra.approvals.store import (
            PendingPromptQueue,
            UnauthorizedAttemptLog,
        )

        class _CoreOnlyStore:
            # core methods only — no audit log, no prompt queue
            def create(self, row: Approval) -> None: ...
            def get(self, approval_id: str) -> Approval | None:
                return None

            def update_handle(self, approval_id: str, handle: dict) -> None: ...
            def update_decision(self, approval_id: str, decision: ApprovalDecision) -> bool:
                return False

            def mark_failed(self, approval_id: str) -> None: ...
            def mark_orphaned(self, approval_id: str) -> None: ...
            def mark_expired(self, approval_id: str) -> None: ...
            def mark_cancelled(self, approval_id: str) -> None: ...
            def list_pending_for_thread(self, thread_id: str) -> list[Approval]:
                return []

            def list_for_thread(self, thread_id: str) -> list[Approval]:
                return []

            def list_all(self, *, limit: int = 200) -> list[Approval]:
                return []

            def acquire_thread_lease(self, thread_id: str, owner: str, ttl_seconds: int = 300) -> bool:
                return True

            def release_thread_lease(self, thread_id: str, owner: str) -> None: ...
            def renew_thread_lease(self, thread_id: str, owner: str, ttl_seconds: int = 300) -> bool:
                return True

        partial = _CoreOnlyStore()
        assert not isinstance(partial, UnauthorizedAttemptLog)
        assert not isinstance(partial, PendingPromptQueue)


def test_created_at_roundtrips_to_within_a_microsecond(
    sqlite_store: SqliteApprovalStore,
) -> None:
    """The ISO format used by the store preserves microseconds; the exact
    timestamp must come back so resume-phase timeout calculations are correct."""
    when = datetime(2024, 6, 1, 12, 30, 45, 123456, tzinfo=UTC)
    row = Approval(
        approval_id="ap_clock",
        thread_id="thr_clock",
        workflow_name="wf",
        tool_name="t",
        resource_name="r",
        status=ApprovalStatus.pending,
        created_at=when,
    )
    sqlite_store.create(row)
    got = sqlite_store.get("ap_clock")
    assert got is not None
    delta = abs(got.created_at - when)
    assert delta < timedelta(microseconds=2)


def test_lazy_load_optional_provider_rewrites_missing_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing optional extra → install hint; transitive import errors stay verbatim."""
    import importlib

    from abt.infra.approvals.store import providers as providers_mod

    # Use an isolated backend — ``dynamodb`` may already be registered by earlier tests.
    backend = "test_missing_optional"
    module_name = "abt.infra.approvals._test_missing_optional"
    monkeypatch.setitem(providers_mod._OPTIONAL_PROVIDER_MODULES, backend, module_name)
    providers_mod.APPROVAL_STORE_PROVIDERS.pop(backend, None)

    def _missing(_name: str) -> None:
        raise ModuleNotFoundError(f"No module named '{module_name}'", name=module_name)

    monkeypatch.setattr(importlib, "import_module", _missing)

    with pytest.raises(RuntimeError, match=f"approvals-{backend}"):
        providers_mod._lazy_load_optional_provider(backend)


def test_lazy_load_optional_provider_bubbles_transitive_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    from abt.infra.approvals.store import providers as providers_mod

    backend = "test_broken_optional"
    module_name = "abt.infra.approvals._test_broken_optional"
    monkeypatch.setitem(providers_mod._OPTIONAL_PROVIDER_MODULES, backend, module_name)
    providers_mod.APPROVAL_STORE_PROVIDERS.pop(backend, None)

    def _broken(_name: str) -> None:
        raise ModuleNotFoundError("No module named 'boto3'", name="boto3")

    monkeypatch.setattr(importlib, "import_module", _broken)

    with pytest.raises(ModuleNotFoundError, match="boto3"):
        providers_mod._lazy_load_optional_provider(backend)


def test_sqlite_drain_holds_the_write_lock_between_its_read_and_its_delete(tmp_path: Path) -> None:
    """Checked directly, not through a racing writer: a second connection cannot start a write mid-drain."""
    import sqlite3
    from contextlib import contextmanager

    db = tmp_path / "lock.sqlite"
    drainer = SqliteApprovalStore(db)
    drainer.enqueue_pending_prompt("t1", "first")
    probes: list[str] = []
    real_cursor = drainer._cursor

    def _probe() -> str:
        other = sqlite3.connect(db, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            return "acquired"
        except sqlite3.OperationalError as exc:
            return str(exc)
        finally:
            other.close()

    class _AfterSelect:
        def __init__(self, cur: Any) -> None:
            self._cur = cur

        def execute(self, sql: str, *args: Any) -> Any:
            result = self._cur.execute(sql, *args)
            if sql.lstrip().startswith("SELECT"):
                probes.append(_probe())
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(self._cur, name)

    @contextmanager
    def cursor():
        with real_cursor() as cur:
            yield _AfterSelect(cur)

    drainer._cursor = cursor
    drained = drainer.drain_pending_prompts("t1")

    assert probes == ["database is locked"]
    assert [p.prompt for p in drained] == ["first"]
    assert drainer.list_pending_prompts("t1") == []
    drainer.close()


def test_sqlite_drain_keeps_a_prompt_enqueued_by_another_connection_mid_drain(tmp_path: Path) -> None:
    """Another process enqueues between the drain's read and its delete: that prompt must stay queued."""
    import threading
    from contextlib import contextmanager

    db = tmp_path / "drain.sqlite"
    drainer, writer = SqliteApprovalStore(db), SqliteApprovalStore(db)
    drainer.enqueue_pending_prompt("t1", "first")
    late = threading.Thread(target=writer.enqueue_pending_prompt, args=("t1", "arrived mid-drain"))
    real_cursor = drainer._cursor

    class _AfterSelect:
        def __init__(self, cur: Any) -> None:
            self._cur = cur

        def execute(self, sql: str, *args: Any) -> Any:
            result = self._cur.execute(sql, *args)
            if sql.lstrip().startswith("SELECT"):
                late.start()
                late.join(timeout=0.5)  # lands now unless the drain holds the write lock
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(self._cur, name)

    @contextmanager
    def cursor():
        with real_cursor() as cur:
            yield _AfterSelect(cur)

    drainer._cursor = cursor
    drained = drainer.drain_pending_prompts("t1")
    late.join(timeout=10)

    assert [p.prompt for p in drained] == ["first"]
    assert [p.prompt for p in writer.list_pending_prompts("t1")] == ["arrived mid-drain"]
    drainer.close()
    writer.close()
