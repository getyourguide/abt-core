"""Unit tests for :class:`DynamoDbApprovalStore` (moto-backed).

Mirrors the contract coverage in
``tests/unit/test_approvals_store_complete.py`` so the DynamoDB backend stays
in lockstep with the SQLite / in-memory implementations.  Each test uses a
fresh moto ``mock_aws`` context and a pristine table so there is no
cross-test state bleed.

Moto gives us a real DynamoDB API surface (conditions, GSI queries, batch
writes) at zero cost — no live AWS account, no DynamoDB Local container.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from moto import mock_aws

# Importing this module self-registers the provider under ``"dynamodb"``.
from abt.exceptions import AbtError
from abt.infra.approvals.dynamodb_store import (
    DynamoDbApprovalStore,
    DynamoDbApprovalStoreProvider,
    required_table_schema,
)
from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalStatus,
)
from abt.infra.approvals.store import (
    APPROVAL_STORE_PROVIDERS,
    ApprovalStore,
    PendingPromptQueue,
    UnauthorizedAttemptLog,
    get_approval_store,
)

_TABLE_NAME = "abt-approvals-test"


def _make_row(
    *,
    approval_id: str = "ap_test",
    thread_id: str = "thr_test",
    status: ApprovalStatus = ApprovalStatus.pending,
    handle: dict | None = None,
    created_at: datetime | None = None,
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
        created_at=created_at or datetime.now(tz=UTC),
    )


@pytest.fixture
def dynamo_store(monkeypatch: pytest.MonkeyPatch):
    """Fresh moto-mocked DynamoDB table + store, torn down per test."""

    # moto needs *some* credentials in the environment even for mocked calls.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    with mock_aws():
        import boto3

        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName=_TABLE_NAME, **required_table_schema())
        client.get_waiter("table_exists").wait(TableName=_TABLE_NAME)
        store = DynamoDbApprovalStore(table_name=_TABLE_NAME, region_name="us-east-1")
        yield store


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    def test_dynamodb_satisfies_approval_store_protocol(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert isinstance(dynamo_store, ApprovalStore)

    def test_dynamodb_implements_unauthorized_attempt_log(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert isinstance(dynamo_store, UnauthorizedAttemptLog)

    def test_dynamodb_implements_pending_prompt_queue(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert isinstance(dynamo_store, PendingPromptQueue)


# ---------------------------------------------------------------------------
# CRUD parity
# ---------------------------------------------------------------------------


class TestCrud:
    def test_create_then_get_roundtrips_all_fields(self, dynamo_store: DynamoDbApprovalStore) -> None:
        row = _make_row(handle={"channel": "C1", "ts": "1.0"})
        dynamo_store.create(row)

        got = dynamo_store.get(row.approval_id)
        assert got is not None
        assert got.approval_id == row.approval_id
        assert got.thread_id == row.thread_id
        assert got.tool_name == row.tool_name
        assert got.tool_args_hash == "abc123"
        assert got.handle == {"channel": "C1", "ts": "1.0"}
        assert got.status == ApprovalStatus.pending
        assert got.config_nonsecret_json == '{"k":"v"}'
        assert got.config_hash == "cfghash"

    def test_get_returns_none_for_unknown_id(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert dynamo_store.get("nope") is None

    def test_create_is_idempotent(self, dynamo_store: DynamoDbApprovalStore) -> None:
        """Second create with the same approval_id must not stomp the first."""
        dynamo_store.create(_make_row())
        dynamo_store.create(_make_row(handle={"changed": True}))
        got = dynamo_store.get("ap_test")
        assert got is not None
        assert got.handle is None, "duplicate create must be a no-op"

    def test_update_handle_persists_dict(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        dynamo_store.update_handle("ap_test", {"channel": "Cnew", "ts": "9.9"})
        got = dynamo_store.get("ap_test")
        assert got is not None
        assert got.handle == {"channel": "Cnew", "ts": "9.9"}


# ---------------------------------------------------------------------------
# CAS semantics
# ---------------------------------------------------------------------------


class TestCas:
    def test_first_decision_wins_second_is_no_op(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        won_a = dynamo_store.update_decision("ap_test", ApprovalDecision.approved, "U_ALICE")
        won_b = dynamo_store.update_decision("ap_test", ApprovalDecision.denied, "U_BOB")
        assert won_a is True
        assert won_b is False

        got = dynamo_store.get("ap_test")
        assert got is not None
        assert got.status == ApprovalStatus.resolved
        assert got.decision == ApprovalDecision.approved
        assert got.decided_by == "U_ALICE"
        assert got.decided_at is not None

    def test_decision_on_unknown_id_returns_false(self, dynamo_store: DynamoDbApprovalStore) -> None:
        # Note: DynamoDB's ConditionExpression on an absent item also fails
        # the condition, so this still returns False — no separate branch.
        assert dynamo_store.update_decision("ghost", ApprovalDecision.approved, "U") is False

    def test_record_decision_keeps_row_pending_and_only_once(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        assert dynamo_store.record_decision("ap_test", ApprovalDecision.denied, "U_FIRST") is True
        assert dynamo_store.record_decision("ap_test", ApprovalDecision.approved, "U_SECOND") is False
        got = dynamo_store.get("ap_test")
        assert got is not None
        assert (got.status, got.decision, got.decided_by) == (
            ApprovalStatus.pending,
            ApprovalDecision.denied,
            "U_FIRST",
        )
        assert dynamo_store.update_decision("ap_test", ApprovalDecision.denied, "U_FIRST") is True


# ---------------------------------------------------------------------------
# Lifecycle transitions
# ---------------------------------------------------------------------------


class TestLifecycle:
    def test_mark_failed_only_from_pending(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        dynamo_store.mark_failed("ap_test")
        assert dynamo_store.get("ap_test").status == ApprovalStatus.failed

        # Idempotent: second mark_failed is a no-op.
        dynamo_store.mark_failed("ap_test")
        assert dynamo_store.get("ap_test").status == ApprovalStatus.failed

    def test_mark_orphaned_only_from_pending(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        dynamo_store.mark_orphaned("ap_test")
        assert dynamo_store.get("ap_test").status == ApprovalStatus.orphaned

    def test_mark_expired_only_from_pending(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        dynamo_store.mark_expired("ap_test")
        assert dynamo_store.get("ap_test").status == ApprovalStatus.expired

    def test_mark_cancelled_accepts_pending_orphaned_failed(self, dynamo_store: DynamoDbApprovalStore) -> None:
        # pending → cancelled
        dynamo_store.create(_make_row(approval_id="ap_a"))
        dynamo_store.mark_cancelled("ap_a")
        assert dynamo_store.get("ap_a").status == ApprovalStatus.cancelled

        # orphaned → cancelled
        dynamo_store.create(_make_row(approval_id="ap_b"))
        dynamo_store.mark_orphaned("ap_b")
        dynamo_store.mark_cancelled("ap_b")
        assert dynamo_store.get("ap_b").status == ApprovalStatus.cancelled

        # failed → cancelled
        dynamo_store.create(_make_row(approval_id="ap_c"))
        dynamo_store.mark_failed("ap_c")
        dynamo_store.mark_cancelled("ap_c")
        assert dynamo_store.get("ap_c").status == ApprovalStatus.cancelled

    def test_mark_cancelled_ignores_resolved(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row())
        dynamo_store.update_decision("ap_test", ApprovalDecision.approved, "U_ALICE")
        # Resolved rows are terminal — cancelling must be a silent no-op.
        dynamo_store.mark_cancelled("ap_test")
        assert dynamo_store.get("ap_test").status == ApprovalStatus.resolved


# ---------------------------------------------------------------------------
# Listing / filtering
# ---------------------------------------------------------------------------


class TestListing:
    def test_list_for_thread_is_chronological(self, dynamo_store: DynamoDbApprovalStore) -> None:
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2025, 1, 1, 12, 0, 1, tzinfo=UTC)
        t2 = datetime(2025, 1, 1, 12, 0, 2, tzinfo=UTC)
        dynamo_store.create(_make_row(approval_id="ap_1", thread_id="T1", created_at=t0))
        dynamo_store.create(_make_row(approval_id="ap_2", thread_id="T1", created_at=t1))
        dynamo_store.create(_make_row(approval_id="ap_3", thread_id="T1", created_at=t2))

        got = dynamo_store.list_for_thread("T1")
        assert [a.approval_id for a in got] == ["ap_1", "ap_2", "ap_3"]

    def test_list_pending_for_thread_excludes_terminal(self, dynamo_store: DynamoDbApprovalStore) -> None:
        t0 = datetime(2025, 1, 1, tzinfo=UTC)
        dynamo_store.create(_make_row(approval_id="ap_p", thread_id="T1", created_at=t0))
        dynamo_store.create(_make_row(approval_id="ap_f", thread_id="T1", created_at=t0))
        dynamo_store.mark_failed("ap_f")

        ids = [a.approval_id for a in dynamo_store.list_pending_for_thread("T1")]
        assert ids == ["ap_p"]

    def test_list_for_different_thread_is_isolated(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.create(_make_row(approval_id="ap_1", thread_id="T1"))
        dynamo_store.create(_make_row(approval_id="ap_2", thread_id="T2"))
        assert [a.approval_id for a in dynamo_store.list_for_thread("T1")] == ["ap_1"]
        assert [a.approval_id for a in dynamo_store.list_for_thread("T2")] == ["ap_2"]

    def test_list_all_returns_most_recent_first(self, dynamo_store: DynamoDbApprovalStore) -> None:
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
        t1 = datetime(2025, 1, 1, 12, 0, 1, tzinfo=UTC)
        dynamo_store.create(_make_row(approval_id="old", created_at=t0))
        dynamo_store.create(_make_row(approval_id="new", created_at=t1))
        got = dynamo_store.list_all(limit=5)
        assert [a.approval_id for a in got] == ["new", "old"]

    def test_list_all_respects_limit(self, dynamo_store: DynamoDbApprovalStore) -> None:
        for i in range(5):
            dynamo_store.create(_make_row(approval_id=f"ap_{i}"))
        got = dynamo_store.list_all(limit=2)
        assert len(got) == 2

    def test_list_all_returns_the_newest_even_when_the_scan_spans_pages(
        self, dynamo_store: DynamoDbApprovalStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Scan order is by key hash: stopping at ``limit`` items would return an arbitrary subset."""
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
        for i in range(20):
            dynamo_store.create(_make_row(approval_id=f"ap_{i:02d}", created_at=t0 + timedelta(minutes=i)))
        table = dynamo_store._table
        real_scan = table.scan
        pages = 0

        def small_pages(**kwargs):
            nonlocal pages
            pages += 1
            return real_scan(Limit=3, **kwargs)

        monkeypatch.setattr(table, "scan", small_pages)

        got = dynamo_store.list_all(limit=4)

        assert pages > 4
        assert [a.approval_id for a in got] == ["ap_19", "ap_18", "ap_17", "ap_16"]

    def test_list_all_reads_only_approval_rows(
        self, dynamo_store: DynamoDbApprovalStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Leases, prompt queues, audit rows and foreign items share the table but must not be scanned."""
        for i in range(3):
            dynamo_store.create(_make_row(approval_id=f"ap_{i}", thread_id=f"T{i}"))
        for i in range(5):
            dynamo_store.acquire_thread_lease(f"L{i}", "owner", ttl_seconds=60)
            dynamo_store.enqueue_pending_prompt(f"Q{i}", "hello")
            dynamo_store.append_unauthorized_attempt("ap_0", "someone", "reason")
            dynamo_store._table.put_item(Item={"PK": f"FOREIGN#{i}", "SK": "X"})
        table = dynamo_store._table
        real_scan = table.scan
        scanned = 0
        calls: list[dict] = []

        def counting_scan(**kwargs):
            nonlocal scanned
            calls.append(kwargs)
            resp = real_scan(**kwargs)
            scanned += resp["ScannedCount"]
            return resp

        monkeypatch.setattr(table, "scan", counting_scan)

        got = dynamo_store.list_all()

        assert sorted(a.approval_id for a in got) == ["ap_0", "ap_1", "ap_2"]
        assert scanned == 3
        assert {c.get("IndexName") for c in calls} == {"GSI1"}

    def test_list_all_access_denied_names_the_missing_index_permission(
        self, dynamo_store: DynamoDbApprovalStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from botocore.exceptions import ClientError

        denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, "Scan")
        monkeypatch.setattr(dynamo_store._table, "scan", lambda **_: (_ for _ in ()).throw(denied))

        with pytest.raises(AbtError, match=r"dynamodb:Scan.*/index/GSI1") as exc_info:
            dynamo_store.list_all()

        assert exc_info.value.code == "E_APPROVAL_STORE_ACCESS_DENIED"

    def test_list_all_other_client_errors_propagate(
        self, dynamo_store: DynamoDbApprovalStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from botocore.exceptions import ClientError

        throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Scan")
        monkeypatch.setattr(dynamo_store._table, "scan", lambda **_: (_ for _ in ()).throw(throttled))

        with pytest.raises(ClientError):
            dynamo_store.list_all()


# ---------------------------------------------------------------------------
# Thread leases
# ---------------------------------------------------------------------------


class TestThreadLease:
    def test_lease_acquire_succeeds_when_free(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60) is True

    def test_lease_second_owner_blocked_while_live(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60) is True
        assert dynamo_store.acquire_thread_lease("T1", "owner_b", ttl_seconds=60) is False

    def test_lease_same_owner_can_renew_via_acquire(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60) is True
        # Same owner re-acquiring is the idempotent self-renewal case.
        assert dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60) is True

    def test_lease_takeover_after_expiry(self, dynamo_store: DynamoDbApprovalStore) -> None:
        # ttl=0 so expires_at is <= now immediately — the conditional PutItem
        # lets the next acquire through the ``expires_at < :now`` branch.
        assert dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=0) is True
        time.sleep(0.01)  # let wall-clock move past expires_at
        assert dynamo_store.acquire_thread_lease("T1", "owner_b", ttl_seconds=60) is True

    def test_renew_by_correct_owner_succeeds(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60)
        assert dynamo_store.renew_thread_lease("T1", "owner_a", ttl_seconds=120) is True

    def test_renew_by_wrong_owner_fails(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60)
        assert dynamo_store.renew_thread_lease("T1", "owner_b", ttl_seconds=120) is False

    def test_release_by_correct_owner_clears_lease(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60)
        dynamo_store.release_thread_lease("T1", "owner_a")
        # Lease is gone — another owner can now acquire.
        assert dynamo_store.acquire_thread_lease("T1", "owner_b", ttl_seconds=60) is True

    def test_release_by_wrong_owner_is_noop(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60)
        dynamo_store.release_thread_lease("T1", "owner_b")  # wrong owner: silent no-op
        # Lease still held by owner_a — owner_b still blocked.
        assert dynamo_store.acquire_thread_lease("T1", "owner_b", ttl_seconds=60) is False


# ---------------------------------------------------------------------------
# Unauthorized-attempt audit log (P4)
# ---------------------------------------------------------------------------


class TestUnauthorizedAttempts:
    def test_append_and_list_preserves_insertion_order(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.append_unauthorized_attempt("ap_x", "U_MALLORY", "not in approvers")
        dynamo_store.append_unauthorized_attempt("ap_x", "U_EVE", "wrong group")

        attempts = dynamo_store.list_unauthorized_attempts("ap_x")
        assert [a.identity for a in attempts] == ["U_MALLORY", "U_EVE"]
        assert [a.reason for a in attempts] == ["not in approvers", "wrong group"]

    def test_attempts_are_scoped_to_approval(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.append_unauthorized_attempt("ap_x", "U_M", "x")
        dynamo_store.append_unauthorized_attempt("ap_y", "U_M", "y")

        assert len(dynamo_store.list_unauthorized_attempts("ap_x")) == 1
        assert len(dynamo_store.list_unauthorized_attempts("ap_y")) == 1

    def test_list_unauthorized_empty_for_unknown_id(self, dynamo_store: DynamoDbApprovalStore) -> None:
        assert dynamo_store.list_unauthorized_attempts("ghost") == []


# ---------------------------------------------------------------------------
# Pending-prompts queue (P5)
# ---------------------------------------------------------------------------


class TestPendingPrompts:
    def test_enqueue_then_list_preserves_order(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.enqueue_pending_prompt("T1", "first prompt", metadata={"n": 1})
        dynamo_store.enqueue_pending_prompt("T1", "second prompt", metadata={"n": 2})

        listed = dynamo_store.list_pending_prompts("T1")
        assert [p.prompt for p in listed] == ["first prompt", "second prompt"]
        assert [p.metadata["n"] for p in listed] == [1, 2]

    def test_list_does_not_drain(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.enqueue_pending_prompt("T1", "p1")
        assert len(dynamo_store.list_pending_prompts("T1")) == 1
        assert len(dynamo_store.list_pending_prompts("T1")) == 1, "list must be non-destructive"

    def test_drain_returns_and_removes(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.enqueue_pending_prompt("T1", "p1")
        dynamo_store.enqueue_pending_prompt("T1", "p2")

        drained = dynamo_store.drain_pending_prompts("T1")
        assert [p.prompt for p in drained] == ["p1", "p2"]
        assert dynamo_store.list_pending_prompts("T1") == []

    def test_concurrent_drains_never_return_the_same_prompt_twice(
        self, dynamo_store: DynamoDbApprovalStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two drainers can both Query the queue before either deletes it; only the one whose
        delete actually removed an item may hand that prompt back."""
        dynamo_store.enqueue_pending_prompt("T1", "p1")
        dynamo_store.enqueue_pending_prompt("T1", "p2")
        snapshot = dynamo_store._query_queue("T1")
        first = dynamo_store.drain_pending_prompts("T1")

        # The second drainer's Query ran before the first drainer's deletes.
        monkeypatch.setattr(dynamo_store, "_query_queue", lambda _thread_id: snapshot)
        second = dynamo_store.drain_pending_prompts("T1")

        assert [p.prompt for p in first] == ["p1", "p2"]
        assert second == []

    def test_drain_is_thread_scoped(self, dynamo_store: DynamoDbApprovalStore) -> None:
        dynamo_store.enqueue_pending_prompt("T1", "p1")
        dynamo_store.enqueue_pending_prompt("T2", "p2")

        dynamo_store.drain_pending_prompts("T1")
        assert dynamo_store.list_pending_prompts("T1") == []
        # T2's queue is untouched.
        assert [p.prompt for p in dynamo_store.list_pending_prompts("T2")] == ["p2"]


# ---------------------------------------------------------------------------
# Provider / resolver integration
# ---------------------------------------------------------------------------


class TestProviderResolution:
    def test_registered_under_dynamodb_name(self) -> None:
        assert "dynamodb" in APPROVAL_STORE_PROVIDERS
        assert APPROVAL_STORE_PROVIDERS["dynamodb"] is DynamoDbApprovalStoreProvider

    def test_provider_requires_table_name(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="table_name"):
            DynamoDbApprovalStoreProvider.build(tmp_path, {})

    def test_provider_reads_table_name_from_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ABT_APPROVALS_DYNAMODB_TABLE", _TABLE_NAME)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

        with mock_aws():
            import boto3

            boto3.client("dynamodb", region_name="us-east-1").create_table(
                TableName=_TABLE_NAME, **required_table_schema()
            )
            store = DynamoDbApprovalStoreProvider.build(tmp_path, {})
            assert isinstance(store, DynamoDbApprovalStore)
            store.create(_make_row())
            assert store.get("ap_test") is not None

    def test_get_approval_store_resolves_dynamodb_backend(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

        with mock_aws():
            import boto3

            boto3.client("dynamodb", region_name="us-east-1").create_table(
                TableName=_TABLE_NAME, **required_table_schema()
            )
            store = get_approval_store(
                tmp_path,
                backend="dynamodb",
                config={"table_name": _TABLE_NAME, "region_name": "us-east-1"},
            )
            assert isinstance(store, DynamoDbApprovalStore)

    def test_required_table_schema_returns_pk_sk_and_gsi(self) -> None:
        schema = required_table_schema()
        key_names = {k["AttributeName"] for k in schema["KeySchema"]}
        assert key_names == {"PK", "SK"}
        gsis = schema["GlobalSecondaryIndexes"]
        assert len(gsis) == 1
        assert gsis[0]["IndexName"] == "GSI1"
        gsi_keys = {k["AttributeName"] for k in gsis[0]["KeySchema"]}
        assert gsi_keys == {"GSI1PK", "GSI1SK"}


# ---------------------------------------------------------------------------
# The table layout is fixed: attribute names cannot be overridden by env vars.
# ---------------------------------------------------------------------------


_LAYOUT_ENV_VARS = (
    "ABT_APPROVALS_DYNAMODB_PK_NAME",
    "ABT_APPROVALS_DYNAMODB_SK_NAME",
    "ABT_APPROVALS_DYNAMODB_GSI",
    "ABT_APPROVALS_DYNAMODB_GSI_PK_NAME",
    "ABT_APPROVALS_DYNAMODB_GSI_SK_NAME",
    "ABT_APPROVALS_DYNAMODB_TTL_ATTR",
)


class TestFixedTableLayout:
    def test_layout_env_vars_do_not_change_the_store_layout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("ABT_APPROVALS_DYNAMODB_TABLE", _TABLE_NAME)
        for name in _LAYOUT_ENV_VARS:
            monkeypatch.setenv(name, "custom_" + name.lower())

        with mock_aws():
            import boto3

            boto3.client("dynamodb", region_name="us-east-1").create_table(
                TableName=_TABLE_NAME, **required_table_schema()
            )
            store = DynamoDbApprovalStoreProvider.build(tmp_path, {})
            store.create(_make_row())
            assert store.get("ap_test") is not None
            assert [a.approval_id for a in store.list_for_thread("thr_test")] == ["ap_test"]
            assert store.acquire_thread_lease("T1", "owner_a", ttl_seconds=60) is True

            items = boto3.client("dynamodb", region_name="us-east-1").scan(TableName=_TABLE_NAME)["Items"]
            assert items
            assert all({"PK", "SK"} <= set(item) for item in items)
            assert any({"GSI1PK", "GSI1SK"} <= set(item) for item in items)
