"""Comprehensive tests for the Jira status-based external-approval provider.

Coverage focus: ``src/abt/adapters/jira/approvals_status.py`` —
``post()``, ``fetch_decision()`` happy and error paths, ``resolve_groups()``,
and the ``initial_status_warn`` guard.

The Jira python lib is short-circuited by patching
:func:`abt.adapters.jira.approvals_status._jira_client`.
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
from abt.contracts.confirmation import ConfirmationRequest
from abt.infra.approvals.models import ApprovalPollResult, AuthorizedApprovers

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeIssue:
    def __init__(self, key: str = "OPS-1", *, status_name: str = "In Progress") -> None:
        self.key = key
        self.fields = type("F", (), {"status": type("S", (), {"name": status_name})()})()
        self.changelog = type("CL", (), {"histories": []})()


def _issue_with_status_and_history(
    status_name: str,
    histories: list[Any],
    *,
    key: str = "OPS-1",
) -> Any:
    """Build a fake issue with a given status and changelog histories list."""

    class _Fields:
        def __init__(self) -> None:
            self.status = type("S", (), {"name": status_name})()

    class _Changelog:
        def __init__(self) -> None:
            self.histories = histories

    class _Issue:
        def __init__(self) -> None:
            self.key = key
            self.fields = _Fields()
            self.changelog = _Changelog()

    return _Issue()


def _history(*, to_status: str, account_id: str = "712020:human", account_type: str = "atlassian") -> Any:
    """Build a single changelog history entry for a status transition."""

    class _Author:
        def __init__(self) -> None:
            self.accountId = account_id
            self.accountType = account_type
            self.displayName = "Human Reviewer"

    class _Item:
        def __init__(self) -> None:
            self.field = "status"
            self.toString = to_status

    class _History:
        def __init__(self) -> None:
            self.author = _Author()
            self.items = [_Item()]

    return _History()


class _FakeJira:
    """Minimal fake JIRA client for approval provider tests."""

    def __init__(
        self,
        *,
        create_key: str = "OPS-99",
        issue_response: Any = None,
        issue_exc: Exception | None = None,
        create_exc: Exception | None = None,
        initial_status: str = "To Do",
    ) -> None:
        self.create_calls: list[dict] = []
        self.issue_calls: list[tuple[str, Any]] = []
        self.add_comment_calls: list[tuple[str, str]] = []
        self._create_key = create_key
        self._initial_status = initial_status
        self._issue_response = issue_response
        self._issue_exc = issue_exc
        self._create_exc = create_exc

    def create_issue(self, *, fields: dict) -> Any:
        self.create_calls.append(fields)
        if self._create_exc:
            raise self._create_exc
        return type("I", (), {"key": self._create_key})()

    def issue(self, key: str, expand: str | None = None, fields: str | None = None) -> Any:
        self.issue_calls.append((key, expand))
        if self._issue_exc:
            raise self._issue_exc
        if self._issue_response is not None:
            return self._issue_response
        return _FakeIssue(key, status_name=self._initial_status)

    def add_comment(self, key: str, body: str) -> dict:
        self.add_comment_calls.append((key, body))
        return {"id": "cmt_1"}

    def myself(self) -> dict:
        return {"accountId": "712020:adapter"}


def _req(
    *,
    tool: str = "delete_records",
    args: dict | None = None,
    workflow: str = "wf_demo",
    agent: str = "agent_demo",
) -> ConfirmationRequest:
    return ConfirmationRequest(
        request_id="r1",
        source="tool_call",
        agent_name=agent,
        tool_name=tool,
        tool_args=args or {"table": "users"},
        metadata={"workflow_name": workflow},
    )


def _cfg() -> JiraStatusApprovalConfig:
    return JiraStatusApprovalConfig(
        server="https://x.atlassian.net",
        email="bot@x.com",
        api_token=SecretStr("ATATT-test"),
        project="OPS",
    )


def _opts(**kw: Any) -> JiraStatusApprovalOptions:
    return JiraStatusApprovalOptions(**kw)


# ---------------------------------------------------------------------------
# post() — handle contents, initial_status_warn
# ---------------------------------------------------------------------------


class TestPost:
    @pytest.mark.asyncio
    async def test_returns_handle_with_audit_and_initial_status(self) -> None:
        fake = _FakeJira(create_key="OPS-42", initial_status="To Do")
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            handle = await JiraStatusExternalApproval().post(
                _req(args={"k": "v"}),
                "ap_1",
                config=_cfg(),
                options=_opts(),
            )
        assert handle["issue_key"] == "OPS-42"
        assert handle["initial_status"] == "To Do"
        assert handle["workflow_name"] == "wf_demo"
        assert handle["agent_name"] == "agent_demo"
        assert handle["tool_name"] == "delete_records"
        assert handle["tool_args"] == {"k": "v"}
        assert handle["approval_id"] == "ap_1"

    @pytest.mark.asyncio
    async def test_create_issue_payload_has_no_parent(self) -> None:
        """Status mode never creates sub-tasks — no parent_issue_key option."""
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts())
        fields = fake.create_calls[0]
        assert "parent" not in fields
        assert fields["project"] == {"key": "OPS"}

    @pytest.mark.asyncio
    async def test_labels_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(
                _req(), "ap_1", config=_cfg(), options=_opts(labels=["abt", "hitl"])
            )
        assert fake.create_calls[0]["labels"] == ["abt", "hitl"]

    @pytest.mark.asyncio
    async def test_description_contains_status_names(self) -> None:
        """The description must tell approvers which statuses to use."""
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(
                _req(),
                "ap_1",
                config=_cfg(),
                options=_opts(approve_status="Approved", deny_status="Rejected"),
            )
        desc = fake.create_calls[0]["description"]
        assert "Approved" in desc
        assert "Rejected" in desc
        # Must not contain the comment-mode instruction that says to post a slash command.
        assert "Reply to this issue with one of the following commands" not in desc

    @pytest.mark.asyncio
    async def test_initial_status_warn_triggers_on_collision(self, caplog: pytest.LogCaptureFixture) -> None:
        """When the created ticket already has a status matching approve_status,
        a WARNING must be emitted so operators can spot the misconfiguration."""
        import logging

        fake = _FakeJira(initial_status="Done")
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            with caplog.at_level(logging.WARNING):
                await JiraStatusExternalApproval().post(
                    _req(), "ap_1", config=_cfg(), options=_opts(approve_status="Done")
                )
        assert any("already matches" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_initial_status_warn_suppressed_when_flag_off(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        fake = _FakeJira(initial_status="Done")
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            with caplog.at_level(logging.WARNING):
                await JiraStatusExternalApproval().post(
                    _req(), "ap_1", config=_cfg(), options=_opts(approve_status="Done", initial_status_warn=False)
                )
        assert not any("already matches" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_handle_returned_when_initial_status_fetch_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        """Regression: a transient failure on the post-creation status fetch
        must NOT orphan the freshly-created Jira ticket.  ``post`` must still
        return a handle (with ``initial_status=""``) so the workflow can poll
        the ticket on the next dispatch."""
        import logging

        class _PartialFailingJira(_FakeJira):
            """Succeeds at create_issue, fails at the follow-up issue() lookup."""

            def issue(self, key: str, expand: str | None = None, fields: str | None = None) -> Any:
                self.issue_calls.append((key, expand))
                raise RuntimeError("jira 503 on status lookup")

        fake = _PartialFailingJira(create_key="OPS-77")
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            with caplog.at_level(logging.WARNING):
                handle = await JiraStatusExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts())
        assert handle["issue_key"] == "OPS-77"
        assert handle["initial_status"] == ""
        assert any("initial-status fetch failed" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_components_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(
                _req(), "ap_1", config=_cfg(), options=_opts(components=["Data Platform"])
            )
        assert fake.create_calls[0]["components"] == [{"name": "Data Platform"}]

    @pytest.mark.asyncio
    async def test_assignee_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(
                _req(), "ap_1", config=_cfg(), options=_opts(assignee="712020:user-id")
            )
        assert fake.create_calls[0]["assignee"] == {"accountId": "712020:user-id"}

    @pytest.mark.asyncio
    async def test_assignee_omitted_when_none(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts())
        assert "assignee" not in fake.create_calls[0]

    @pytest.mark.asyncio
    async def test_priority_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts(priority="High"))
        assert fake.create_calls[0]["priority"] == {"name": "High"}

    @pytest.mark.asyncio
    async def test_priority_omitted_when_none(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            await JiraStatusExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts())
        assert "priority" not in fake.create_calls[0]


# ---------------------------------------------------------------------------
# fetch_decision() — full decision path, pending paths, error paths
# ---------------------------------------------------------------------------


class TestFetchDecision:
    @pytest.mark.asyncio
    async def test_returns_pending_when_handle_missing_issue_key(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision({}, config=_cfg(), options=_opts())
        assert r.status == "pending"
        assert fake.issue_calls == []

    @pytest.mark.asyncio
    async def test_jira_api_error_returns_pending(self) -> None:
        fake = _FakeJira(issue_exc=RuntimeError("jira 503"))
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_approve_when_human_transitions_to_done(self) -> None:
        issue = _issue_with_status_and_history(
            "Done",
            [_history(to_status="Done", account_id="712020:human")],
        )
        fake = _FakeJira(issue_response=issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r == ApprovalPollResult.decided(approved=True, decided_by="712020:human")

    @pytest.mark.asyncio
    async def test_deny_when_human_transitions_to_wont_do(self) -> None:
        issue = _issue_with_status_and_history(
            "Won't Do",
            [_history(to_status="Won't Do", account_id="712020:human")],
        )
        fake = _FakeJira(issue_response=issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r == ApprovalPollResult.decided(approved=False, decided_by="712020:human")

    @pytest.mark.asyncio
    async def test_pending_when_status_is_intermediate(self) -> None:
        issue = _issue_with_status_and_history("In Progress", [])
        fake = _FakeJira(issue_response=issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_bot_transition_skipped_returns_pending(self) -> None:
        """F12 — a bot automation moving the ticket to Done must not approve."""
        issue = _issue_with_status_and_history(
            "Done",
            [_history(to_status="Done", account_id="bot-1", account_type="app")],
        )
        fake = _FakeJira(issue_response=issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_adapters_own_account_transition_cannot_approve(self) -> None:
        issue = _issue_with_status_and_history("Done", [_history(to_status="Done", account_id="712020:adapter")])
        attempts: list[tuple[str, str, str]] = []
        with patch.object(jira_status_mod, "_jira_client", return_value=_FakeJira(issue_response=issue)):
            r = await JiraStatusExternalApproval().poll(
                {"issue_key": "OPS-1"},
                "ap_1",
                config=_cfg(),
                options=_opts(),
                allowed=AuthorizedApprovers(users=["712020:adapter"]),
                on_unauthorized=lambda *a: attempts.append(a),
            )
        assert r.status == "pending"
        assert attempts == [("ap_1", "712020:adapter", "adapter_own_identity")]

    @pytest.mark.asyncio
    async def test_human_picked_after_bot_transition(self) -> None:
        """If a bot transitioned first and then a human also transitioned, pick human."""
        bot_hist = _history(to_status="Done", account_id="bot-1", account_type="app")
        human_hist = _history(to_status="Done", account_id="712020:human")
        issue = _issue_with_status_and_history("Done", [bot_hist, human_hist])
        fake = _FakeJira(issue_response=issue)
        with patch.object(jira_status_mod, "_jira_client", return_value=fake):
            r = await JiraStatusExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.approved is True
        assert r.decided_by == "712020:human"


# ---------------------------------------------------------------------------
# resolve_groups — fail-closed on HTTP failure, parses live response shape
# ---------------------------------------------------------------------------


class TestResolveGroups:
    @pytest.mark.asyncio
    async def test_returns_empty_on_http_error(self) -> None:
        import httpx

        class _BoomResponse:
            def raise_for_status(self) -> None:
                raise httpx.HTTPStatusError(
                    "503", request=httpx.Request("GET", "http://x"), response=httpx.Response(503)
                )

            def json(self) -> Any:
                return []

        class _BoomClient:
            async def __aenter__(self) -> _BoomClient:
                return self

            async def __aexit__(self, *a: Any) -> None:
                return None

            async def get(self, *_a: Any, **_kw: Any) -> _BoomResponse:
                return _BoomResponse()

        with patch("httpx.AsyncClient", lambda *a, **k: _BoomClient()):
            groups = await JiraStatusExternalApproval().resolve_groups("712020:abc", config=_cfg())
        assert groups == set()

    @pytest.mark.asyncio
    async def test_parses_live_response_shape(self) -> None:
        class _OkResponse:
            def __init__(self, payload: list[dict]) -> None:
                self._payload = payload

            def raise_for_status(self) -> None:
                return None

            def json(self) -> list[dict]:
                return self._payload

        class _OkClient:
            def __init__(self, payload: list[dict]) -> None:
                self._payload = payload

            async def __aenter__(self) -> _OkClient:
                return self

            async def __aexit__(self, *a: Any) -> None:
                return None

            async def get(self, *_a: Any, **_kw: Any) -> _OkResponse:
                return _OkResponse(self._payload)

        payload = [{"name": "mock-oncall"}, {"groupId": "ggg-123", "name": ""}, {"name": "", "groupId": ""}]
        with patch("httpx.AsyncClient", lambda *a, **k: _OkClient(payload)):
            groups = await JiraStatusExternalApproval().resolve_groups("712020:abc", config=_cfg())
        assert groups == {"mock-oncall", "ggg-123"}
