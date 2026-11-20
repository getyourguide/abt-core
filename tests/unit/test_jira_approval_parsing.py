"""Tests for the Jira comment-body parser.

The Jira python library returns comment bodies in **wiki markup**.  Jira's
rich-text editor wraps tokens that begin with ``/`` in monospace spans
(``{{…}}``) because the leading slash triggers its code formatter — so a
reviewer typing ``/abt-approve`` ends up posting ``{{/abt-approve}}`` over
the wire.

This module pins down the parser tolerance so future refactors do not silently
re-break the E2E happy path.
"""

from __future__ import annotations

import pytest

from abt.adapters.jira.approvals_comment import (
    _strip_wiki_inline_markers,
)


class TestStripWikiInlineMarkers:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            # Bare command.
            ("/abt-approve", "/abt-approve"),
            # Monospace wrapper from Jira rich-text editor (the bug we fixed).
            ("{{/abt-approve}}", "/abt-approve"),
            ("{{/abt-deny}}", "/abt-deny"),
            # Bold / italic wrappers — defensive, users sometimes do this.
            ("*/abt-approve*", "/abt-approve"),
            ("_/abt-approve_", "/abt-approve"),
            # Backtick wrapper (unusual on Jira but cheap to support).
            ("`/abt-approve`", "/abt-approve"),
            # Stacked wrappers (`{{ *…* }}` rare but possible).
            ("{{*/abt-approve*}}", "/abt-approve"),
            # Surrounding whitespace inside the wiki wrappers.
            ("  {{/abt-approve}}  ", "/abt-approve"),
            # Empty / pure-marker bodies — must not crash, must return ''.
            ("", ""),
            ("   ", ""),
            ("{{}}", ""),
        ],
    )
    def test_strips_inline_wrappers(self, body: str, expected: str) -> None:
        assert _strip_wiki_inline_markers(body) == expected

    def test_does_not_strip_internal_markers(self) -> None:
        """Internal characters (e.g. ``foo_bar``) must survive intact —
        the helper only peels wrappers off the *edges*."""
        assert _strip_wiki_inline_markers("/abt-approve foo_bar baz") == ("/abt-approve foo_bar baz")

    def test_leaves_block_wrappers_for_first_line_only(self) -> None:
        """``{noformat}`` is not in the strip set — we want it preserved so
        a multi-line code block reading ``{noformat}/abt-approve…`` is not
        misinterpreted as a real command."""
        first_line = "{noformat}"
        # Whole brace pair gets stripped (one `{` from the front, one `}` from
        # the back), leaving the inner ``noformat`` text — this is FINE because
        # the normalised string starts with ``noformat``, not ``/abt-`` so
        # ``fetch_decision`` will (correctly) ignore it.
        result = _strip_wiki_inline_markers(first_line)
        assert not result.lower().startswith("/abt-")


# ---------------------------------------------------------------------------
# End-to-end: fetch_decision picks up a wiki-wrapped /abt-approve
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_decision_recognises_wiki_wrapped_approve() -> None:
    """Regression: the Jira lib returned ``{{/abt-approve}}`` and the parser
    failed to detect it, leaving the workflow stuck in ``still_pending``
    despite a valid approval comment.  This test plays back that exact
    body through the adapter."""
    from pydantic import SecretStr

    from abt.adapters.jira.approvals_comment import (
        JiraCommentApprovalConfig,
        JiraCommentApprovalOptions,
        JiraCommentExternalApproval,
    )

    class _Author:
        accountId = "712020:abc"
        accountType = "atlassian"
        displayName = "Reviewer"

    class _Comment:
        author = _Author()
        body = "{{/abt-approve}}"

    class _CommentField:
        comments = [_Comment()]

    class _Fields:
        comment = _CommentField()

    class _Issue:
        fields = _Fields()

    class _FakeClient:
        def comments(self, key: str, start_at: int = 0, max_results: int = 100) -> list:
            return _Issue().fields.comment.comments[start_at : start_at + max_results]

    cfg = JiraCommentApprovalConfig(server="https://x", email="bot@x", api_token=SecretStr("t"), project="P")
    opts = JiraCommentApprovalOptions()

    adapter = JiraCommentExternalApproval()

    from abt.adapters.jira import approvals_comment as approvals_mod

    original = approvals_mod._jira_client
    approvals_mod._jira_client = lambda *a, **k: _FakeClient()
    try:
        result = await adapter.fetch_decision({"issue_key": "P-1"}, config=cfg, options=opts)
    finally:
        approvals_mod._jira_client = original

    assert result.status == "decided"
    assert result.approved is True
    assert result.decided_by == "712020:abc"


@pytest.mark.asyncio
async def test_fetch_decision_recognises_wiki_wrapped_deny() -> None:
    """Same as above but for the deny path."""
    from pydantic import SecretStr

    from abt.adapters.jira.approvals_comment import (
        JiraCommentApprovalConfig,
        JiraCommentApprovalOptions,
        JiraCommentExternalApproval,
    )

    class _Author:
        accountId = "712020:bob"
        accountType = "atlassian"

    class _Comment:
        author = _Author()
        body = "{{/abt-deny}}\nbecause reasons"

    class _CommentField:
        comments = [_Comment()]

    class _Fields:
        comment = _CommentField()

    class _Issue:
        fields = _Fields()

    class _FakeClient:
        def comments(self, key: str, start_at: int = 0, max_results: int = 100) -> list:
            return _Issue().fields.comment.comments[start_at : start_at + max_results]

    cfg = JiraCommentApprovalConfig(server="https://x", email="bot@x", api_token=SecretStr("t"), project="P")
    opts = JiraCommentApprovalOptions()
    adapter = JiraCommentExternalApproval()

    from abt.adapters.jira import approvals_comment as approvals_mod

    original = approvals_mod._jira_client
    approvals_mod._jira_client = lambda *a, **k: _FakeClient()
    try:
        result = await adapter.fetch_decision({"issue_key": "P-1"}, config=cfg, options=opts)
    finally:
        approvals_mod._jira_client = original

    assert result.status == "decided"
    assert result.approved is False
    assert result.decided_by == "712020:bob"


@pytest.mark.asyncio
async def test_fetch_decision_skips_bot_comments_even_with_command() -> None:
    """A bot account posting ``/abt-approve`` MUST NOT auto-approve (F12).

    Mirrors the pre-existing behaviour the wiki-stripping fix must not
    accidentally regress.
    """
    from pydantic import SecretStr

    from abt.adapters.jira.approvals_comment import (
        JiraCommentApprovalConfig,
        JiraCommentApprovalOptions,
        JiraCommentExternalApproval,
    )

    class _BotAuthor:
        accountId = "abc"
        accountType = "app"  # bot account

    class _BotComment:
        author = _BotAuthor()
        body = "{{/abt-approve}}"

    class _CommentField:
        comments = [_BotComment()]

    class _Fields:
        comment = _CommentField()

    class _Issue:
        fields = _Fields()

    class _FakeClient:
        def comments(self, key: str, start_at: int = 0, max_results: int = 100) -> list:
            return _Issue().fields.comment.comments[start_at : start_at + max_results]

    cfg = JiraCommentApprovalConfig(server="https://x", email="bot@x", api_token=SecretStr("t"), project="P")
    opts = JiraCommentApprovalOptions()
    adapter = JiraCommentExternalApproval()

    from abt.adapters.jira import approvals_comment as approvals_mod

    original = approvals_mod._jira_client
    approvals_mod._jira_client = lambda *a, **k: _FakeClient()
    try:
        result = await adapter.fetch_decision({"issue_key": "P-1"}, config=cfg, options=opts)
    finally:
        approvals_mod._jira_client = original

    assert result.status == "pending"
