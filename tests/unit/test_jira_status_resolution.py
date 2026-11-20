"""Tests for JiraStatusExternalApproval.update_resolved.

The provider adds a resolution comment to the ticket using the shared
``build_resolution_comment`` helper from ``_common.py``.  Tests verify:
- The comment is posted to the correct issue.
- Audit fields from the handle are included in the comment body.
- ``update_resolved`` is a no-op when the handle has no issue_key.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from abt.adapters.jira.approvals_status import (
    JiraStatusApprovalConfig,
    JiraStatusApprovalOptions,
    JiraStatusExternalApproval,
)
from abt.infra.approvals.models import ApprovalDecision

# ---------------------------------------------------------------------------
# Shared test-double helpers
# ---------------------------------------------------------------------------


class _FakeJira:
    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []

    def add_comment(self, issue_key: str, body: str) -> dict[str, Any]:
        self.comments.append((issue_key, body))
        return {"id": "cmt_1"}


@pytest.fixture(autouse=True)
def _patch_jira(monkeypatch: pytest.MonkeyPatch) -> _FakeJira:
    fake = _FakeJira()
    monkeypatch.setattr(
        "abt.adapters.jira.approvals_status._jira_client",
        lambda config: fake,
    )
    return fake


def _cfg() -> JiraStatusApprovalConfig:
    return JiraStatusApprovalConfig(
        server="https://example.atlassian.net",
        email="bot@example.com",
        api_token=SecretStr("ATATT-test"),
        project="OPS",
    )


def _opts() -> JiraStatusApprovalOptions:
    return JiraStatusApprovalOptions()


def _full_handle() -> dict[str, Any]:
    return {
        "issue_key": "OPS-123",
        "initial_status": "To Do",
        "workflow_name": "wf_x",
        "agent_name": "agent_x",
        "tool_name": "delete_records",
        "tool_args": {"table": "users", "where": "id=1"},
        "approval_id": "ap_abc123",
    }


# ---------------------------------------------------------------------------
# update_resolved tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_resolved_posts_comment_with_audit_fields(_patch_jira: _FakeJira) -> None:
    ea = JiraStatusExternalApproval()
    await ea.update_resolved(
        _full_handle(),
        ApprovalDecision.approved,
        "U_ALICE",
        config=_cfg(),
        options=_opts(),
    )
    assert len(_patch_jira.comments) == 1
    issue_key, body = _patch_jira.comments[0]
    assert issue_key == "OPS-123"
    assert "delete_records" in body
    assert '"table": "users"' in body
    assert "wf_x" in body
    assert "U_ALICE" in body
    assert "\u2705 Approved" in body


@pytest.mark.asyncio
async def test_update_resolved_denied_banner(_patch_jira: _FakeJira) -> None:
    ea = JiraStatusExternalApproval()
    await ea.update_resolved(
        _full_handle(),
        ApprovalDecision.denied,
        "U_BOB",
        config=_cfg(),
        options=_opts(),
    )
    _, body = _patch_jira.comments[0]
    assert "\u274c Denied" in body
    assert "U_BOB" in body


@pytest.mark.asyncio
async def test_update_resolved_skips_when_no_issue_key(_patch_jira: _FakeJira) -> None:
    ea = JiraStatusExternalApproval()
    await ea.update_resolved({}, ApprovalDecision.approved, "U_ALICE", config=_cfg(), options=_opts())
    assert _patch_jira.comments == []


@pytest.mark.asyncio
async def test_update_resolved_renders_jira_mention(_patch_jira: _FakeJira) -> None:
    """Jira Cloud accountIds must be rendered as ``[~accountid:…]`` mentions."""
    aid = "712020:00000000-0000-0000-0000-000000000005"
    ea = JiraStatusExternalApproval()
    await ea.update_resolved(_full_handle(), ApprovalDecision.approved, aid, config=_cfg(), options=_opts())
    _, body = _patch_jira.comments[0]
    assert f"[~accountid:{aid}]" in body


class TestFormatDecidedBy:
    def test_account_id_becomes_mention(self) -> None:
        ad = JiraStatusExternalApproval()
        assert (
            ad.format_decided_by("712020:00000000-0000-0000-0000-000000000005")
            == "[~accountid:712020:00000000-0000-0000-0000-000000000005]"
        )

    def test_display_name_falls_back_to_monospace(self) -> None:
        ad = JiraStatusExternalApproval()
        assert ad.format_decided_by("alice") == "{{alice}}"

    def test_empty_returns_unknown_token(self) -> None:
        ad = JiraStatusExternalApproval()
        assert ad.format_decided_by("") == "_(unknown)_"
