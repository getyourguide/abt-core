"""``list_approvals`` owns the display order and the row cap for every store backend."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

from abt.commands import approvals as approvals_cmd
from abt.infra.approvals.dynamodb_store import DynamoDbApprovalStore, required_table_schema
from abt.infra.approvals.models import Approval, ApprovalStatus
from abt.infra.approvals.store import InMemoryApprovalStore, SqliteApprovalStore

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _row(approval_id: str, thread_id: str, minute: int) -> Approval:
    return Approval(
        approval_id=approval_id,
        thread_id=thread_id,
        workflow_name="wf",
        tool_name="tool",
        tool_args_hash="h",
        resource_name="res",
        resource_type="slack",
        status=ApprovalStatus.pending,
        config_nonsecret_json="{}",
        config_hash="c",
        prompt_index=0,
        created_at=_T0 + timedelta(minutes=minute),
    )


@pytest.fixture(params=["sqlite", "memory", "dynamodb"])
def store(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    if request.param == "sqlite":
        s = SqliteApprovalStore(tmp_path / "a.sqlite")
        yield s
        s.close()
    elif request.param == "memory":
        yield InMemoryApprovalStore()
    else:
        for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            monkeypatch.setenv(key, "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        with mock_aws():
            import boto3

            boto3.client("dynamodb", region_name="us-east-1").create_table(TableName="t", **required_table_schema())
            yield DynamoDbApprovalStore(table_name="t", region_name="us-east-1")


@pytest.fixture
def seeded(store: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    for i in range(3):
        store.create(_row(f"a{i}", "thr_a", minute=i))
        store.create(_row(f"b{i}", "thr_b", minute=10 + i))
    monkeypatch.setattr(approvals_cmd, "_store", lambda _root: store)
    return store


def _ids(**kwargs: Any) -> list[str]:
    return [r.approval_id for r in approvals_cmd.list_approvals(Path("."), **kwargs)]


def test_both_paths_list_newest_first(seeded: Any) -> None:
    assert _ids() == ["b2", "b1", "b0", "a2", "a1", "a0"]
    assert _ids(thread_id="thr_a") == ["a2", "a1", "a0"]


def test_thread_path_is_capped_to_the_newest_rows(seeded: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(approvals_cmd, "_LIST_LIMIT", 2)
    assert _ids(thread_id="thr_a") == ["a2", "a1"]
    assert _ids() == ["b2", "b1"]


def test_display_order_does_not_depend_on_the_store_order(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row("old", "t", 0), _row("mid", "t", 1), _row("new", "t", 2)]

    class AscendingStore:
        def list_all(self, limit: int = 200) -> list[Approval]:
            return rows

        def list_for_thread(self, thread_id: str) -> list[Approval]:
            return rows

    monkeypatch.setattr(approvals_cmd, "_store", lambda _root: AscendingStore())
    assert _ids() == ["new", "mid", "old"]
    assert _ids(thread_id="t") == ["new", "mid", "old"]
