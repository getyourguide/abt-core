"""Tests for the Jira status-based approval provider's decision logic.

Focuses on:
- Case-insensitive status name matching (including localised statuses).
- Changelog walk correctness: newest-first ordering, field name matching.
- Bot-author skipping (F12 parity with jira-comment mode).
- Missing/empty changelog edge cases.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from abt.adapters.jira import approvals_status as jira_status_mod
from abt.adapters.jira.approvals_status import (
    JiraStatusApprovalConfig,
    JiraStatusApprovalOptions,
    JiraStatusExternalApproval,
)

# ---------------------------------------------------------------------------
# Test-double helpers
# ---------------------------------------------------------------------------


def _cfg() -> JiraStatusApprovalConfig:
    return JiraStatusApprovalConfig(
        server="https://x.atlassian.net",
        email="bot@x.com",
        api_token=SecretStr("ATATT-test"),
        project="OPS",
    )


def _opts(**kw: Any) -> JiraStatusApprovalOptions:
    return JiraStatusApprovalOptions(**kw)


def _make_issue(status_name: str, histories: list[Any]) -> Any:
    class _Fields:
        status = type("S", (), {"name": status_name})()

    class _Changelog:
        def __init__(self) -> None:
            self.histories = histories

    class _Issue:
        fields = _Fields()

        def __init__(self) -> None:
            self.changelog = _Changelog()

    return _Issue()


def _make_history(
    *,
    to_status: str,
    account_id: str = "712020:alice",
    account_type: str = "atlassian",
    field_name: str = "status",
) -> Any:
    class _Author:
        def __init__(self) -> None:
            self.accountId = account_id
            self.accountType = account_type
            self.displayName = "Reviewer"

    class _Item:
        def __init__(self) -> None:
            self.field = field_name
            self.toString = to_status

    class _History:
        def __init__(self) -> None:
            self.author = _Author()
            self.items = [_Item()]

    return _History()


class _FakeJira:
    def __init__(self, issue_response: Any) -> None:
        self._response = issue_response

    def issue(self, key: str, expand: str | None = None, fields: str | None = None) -> Any:
        return self._response

    def add_comment(self, key: str, body: str) -> dict:
        return {}


# ---------------------------------------------------------------------------
# Case-insensitive status matching
# ---------------------------------------------------------------------------


class TestCaseInsensitiveMatching:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "actual_status",
        ["Done", "done", "DONE", "DoNe"],
    )
    async def test_approve_status_matched_case_insensitively(self, actual_status: str) -> None:
        issue = _make_issue(actual_status, [_make_history(to_status=actual_status)])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"},
                config=_cfg(),
                options=_opts(approve_status="Done", deny_status="Won't Do"),
            )
        assert r.status == "decided"
        assert r.approved is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "actual_status",
        ["Won't Do", "won't do", "WON'T DO"],
    )
    async def test_deny_status_matched_case_insensitively(self, actual_status: str) -> None:
        issue = _make_issue(actual_status, [_make_history(to_status=actual_status)])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"},
                config=_cfg(),
                options=_opts(approve_status="Done", deny_status="Won't Do"),
            )
        assert r.status == "decided"
        assert r.approved is False

    @pytest.mark.asyncio
    async def test_localised_status_name_works_when_configured(self) -> None:
        """Operators on non-English Jira instances set localised status names."""
        issue = _make_issue("Erledigt", [_make_history(to_status="Erledigt")])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"},
                config=_cfg(),
                options=_opts(approve_status="erledigt", deny_status="Abgelehnt"),
            )
        assert r.approved is True


# ---------------------------------------------------------------------------
# Changelog walk
# ---------------------------------------------------------------------------


class TestChangelogWalk:
    @pytest.mark.asyncio
    async def test_picks_last_matching_human_transition(self) -> None:
        """Changelog is walked newest-first (list reversed). First matching
        human transition wins."""
        older = _make_history(to_status="Done", account_id="712020:first")
        newer = _make_history(to_status="Done", account_id="712020:second")
        # newer is appended after older in history list; reversed → newer first.
        issue = _make_issue("Done", [older, newer])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        # Newest transition wins.
        assert r.decided_by == "712020:second"

    @pytest.mark.asyncio
    async def test_skips_non_status_field_items(self) -> None:
        """Only items whose field == 'status' should count."""
        unrelated = _make_history(to_status="Done", field_name="assignee")
        status_hist = _make_history(to_status="Done", account_id="712020:human")
        issue = _make_issue("Done", [unrelated, status_hist])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.decided_by == "712020:human"

    @pytest.mark.asyncio
    async def test_pending_when_decisive_history_has_no_author(self) -> None:
        """Most recent status transition has author=None → pending (no fallback to older entry)."""

        class _NoAuthorHistory:
            author = None
            items = [type("I", (), {"field": "status", "toString": "Done"})()]

        issue = _make_issue("Done", [_NoAuthorHistory()])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_pending_when_bot_made_most_recent_transition_even_with_older_human(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Regression: bot sets approve_status after a human did — must return pending.

        Without the fix the scan would skip the bot entry and find the earlier
        human entry, incorrectly approving the request.
        """
        import logging

        human_hist = _make_history(to_status="Done", account_id="712020:human")
        bot_hist = _make_history(to_status="Done", account_id="bot", account_type="app")
        # list order: [human_hist (older), bot_hist (newer)]; reversed → bot first
        issue = _make_issue("Done", [human_hist, bot_hist])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            with caplog.at_level(logging.WARNING):
                r = await JiraStatusExternalApproval().fetch_decision(
                    {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
                )
        assert r.status == "pending"
        assert any("bot" in rec.message.lower() or "automation" in rec.message.lower() for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_pending_when_changelog_is_empty(self) -> None:
        issue = _make_issue("Done", [])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_pending_with_warning_when_all_transitions_are_bot(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        bot_hist = _make_history(to_status="Done", account_id="bot", account_type="app")
        issue = _make_issue("Done", [bot_hist])
        fake = _FakeJira(issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            with caplog.at_level(logging.WARNING):
                r = await JiraStatusExternalApproval().fetch_decision(
                    {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
                )
        assert r.status == "pending"
        assert any("bot" in r.message.lower() or "human" in r.message.lower() for r in caplog.records)
