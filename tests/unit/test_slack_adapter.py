"""``abt.adapters.slack``: the ``slack_thread`` source, the ``slack`` exposure and its mrkdwn formatting."""

from __future__ import annotations

import logging
import sys
import types

import pytest

from abt.adapters.slack import slack_dispatcher, slack_thread_provider
from abt.core.orchestrator import RunResult


class _FakeClient:
    def __init__(self, token: str) -> None:
        self.token = token
        self.posts: list[dict] = []
        self.uploads: list[dict] = []
        self.replies_messages: list[dict] | None = None

    def conversations_replies(self, *, channel: str, ts: str, limit: int):
        if self.replies_messages is not None:
            return {"messages": self.replies_messages}
        return {
            "messages": [
                {"user": "U1", "text": "hello"},
                {"bot_id": "B2", "text": "world"},
            ]
        }

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"999.{len(self.posts):03d}"}

    def files_upload_v2(self, **kwargs):
        self.uploads.append(kwargs)
        return {"ok": True}


def _install_fake_slack_sdk(
    monkeypatch,
    *,
    replies_messages: list[dict] | None = None,
):
    module = types.ModuleType("slack_sdk")
    created: list[_FakeClient] = []

    class _WebClient:
        def __init__(self, token: str) -> None:
            client = _FakeClient(token)
            if replies_messages is not None:
                client.replies_messages = replies_messages
            created.append(client)
            self._client = client

        def conversations_replies(self, **kwargs):
            return self._client.conversations_replies(**kwargs)

        def chat_postMessage(self, **kwargs):
            return self._client.chat_postMessage(**kwargs)

        def files_upload_v2(self, **kwargs):
            return self._client.files_upload_v2(**kwargs)

    module.WebClient = _WebClient
    monkeypatch.setitem(sys.modules, "slack_sdk", module)
    return created


def test_slack_thread_provider_fetches_and_formats(monkeypatch) -> None:
    _install_fake_slack_sdk(monkeypatch)
    got = slack_thread_provider(
        credentials={"bot_token": "xoxb-test"},
        config={
            "channel_id": "C0MOCK00002",
            "thread_ts": "1700000000.000002",
            "max_messages": 10,
        },
    )
    assert "[U1] hello" in got
    assert "[bot:B2] world" in got


def test_slack_thread_provider_includes_attachment_when_text_empty(monkeypatch) -> None:
    _install_fake_slack_sdk(
        monkeypatch,
        replies_messages=[
            {
                "bot_id": "BDATADOG",
                "text": "",
                "attachments": [
                    {
                        "pretext": "Triggered: High CPU",
                        "text": "Host: web-1",
                        "fields": [{"title": "Priority", "value": "P1"}],
                    }
                ],
            },
            {"user": "U1", "text": "investigating"},
        ],
    )
    got = slack_thread_provider(
        credentials={"bot_token": "xoxb-test"},
        config={
            "channel_id": "C0MOCK00002",
            "thread_ts": "1775669862.514149",
            "max_messages": 50,
        },
    )
    assert "[bot:BDATADOG]" in got
    assert "Triggered: High CPU" in got
    assert "Host: web-1" in got
    assert "Priority: P1" in got
    assert "[U1] investigating" in got


def test_slack_thread_provider_includes_blocks_only_message(monkeypatch) -> None:
    _install_fake_slack_sdk(
        monkeypatch,
        replies_messages=[
            {
                "user": "UBOT",
                "text": "",
                "blocks": [
                    {"type": "header", "text": {"type": "plain_text", "text": "Alert title"}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": "*Details* here"}},
                ],
            },
        ],
    )
    got = slack_thread_provider(
        credentials={"bot_token": "xoxb-test"},
        config={
            "channel_id": "C0MOCK00002",
            "thread_ts": "1.0",
        },
    )
    assert "[UBOT]" in got
    assert "Alert title" in got
    assert "*Details* here" in got


def test_slack_dispatcher_posts_to_channel_or_thread(monkeypatch) -> None:
    created = _install_fake_slack_sdk(monkeypatch)
    res = RunResult(ok=True, text="final message")
    slack_dispatcher(
        result=res,
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    assert created[0].posts[0]["channel"] == "C0MOCK00002"
    assert "thread_ts" not in created[0].posts[0]

    slack_dispatcher(
        result=res,
        config={"channel_id": "C0MOCK00002", "thread_ts": "1700000000.000002"},
        credentials={"bot_token": "xoxb-test"},
    )
    assert created[1].posts[0]["thread_ts"] == "1700000000.000002"


def test_slack_dispatcher_attach_path_uploads_instead_of_posting_text(monkeypatch, tmp_path) -> None:
    created = _install_fake_slack_sdk(monkeypatch)
    file_path = tmp_path / "report.pdf"
    file_path.write_bytes(b"%PDF-1.4 fake")
    slack_dispatcher(
        result=RunResult(ok=True, text="see attached"),
        config={"channel_id": "C0MOCK00002", "thread_ts": "123.456", "attach_path": str(file_path)},
        credentials={"bot_token": "xoxb-test"},
    )
    assert created[0].posts == []
    upload = created[0].uploads[0]
    assert upload["channel"] == "C0MOCK00002"
    assert upload["thread_ts"] == "123.456"
    assert upload["file"] == str(file_path)
    assert upload["initial_comment"] == "see attached"


def test_slack_dispatcher_attach_path_with_footnote_warns_and_concatenates(monkeypatch, tmp_path, caplog) -> None:
    """files.completeUploadExternal's initial_comment has no Block Kit support, so a footnote
    alongside an attachment is concatenated into the plain-text comment as before, with a
    warning logged noting the footer can't render distinctly in this case."""
    created = _install_fake_slack_sdk(monkeypatch)
    file_path = tmp_path / "report.pdf"
    file_path.write_bytes(b"%PDF-1.4 fake")
    with caplog.at_level(logging.WARNING):
        slack_dispatcher(
            result=RunResult(ok=True, text="see attached", footnote="Tokens used: 100 in · 5 out"),
            config={"channel_id": "C0MOCK00002", "attach_path": str(file_path)},
            credentials={"bot_token": "xoxb-test"},
        )
    client = created[0]
    assert client.posts == []
    upload = client.uploads[0]
    assert upload["initial_comment"] == "see attached\n\nTokens used: 100 in · 5 out"
    assert "no Block Kit support" in caplog.text


def test_slack_dispatcher_attach_path_missing_file_falls_back_to_text(monkeypatch, tmp_path, caplog) -> None:
    """A templated attach_path (e.g. an agent that only sometimes writes a report) that
    resolves to a missing file must not drop the Slack reply -- it's the primary deliverable."""
    created = _install_fake_slack_sdk(monkeypatch)
    with caplog.at_level(logging.WARNING):
        slack_dispatcher(
            result=RunResult(ok=True, text="see attached"),
            config={"channel_id": "C0MOCK00002", "attach_path": str(tmp_path / "missing.png")},
            credentials={"bot_token": "xoxb-test"},
        )
    assert created[0].uploads == []
    assert created[0].posts[0]["text"] == "see attached"
    assert "does not exist" in caplog.text


def test_slack_dispatcher_blank_attach_path_posts_text_as_before(monkeypatch) -> None:
    created = _install_fake_slack_sdk(monkeypatch)
    slack_dispatcher(
        result=RunResult(ok=True, text="no attachment here"),
        config={"channel_id": "C0MOCK00002", "attach_path": ""},
        credentials={"bot_token": "xoxb-test"},
    )
    assert created[0].uploads == []
    assert created[0].posts[0]["text"] == "no attachment here"


def test_slack_dispatcher_require_thread_ts_blocks_unthreaded_post(monkeypatch) -> None:
    """A reply-only workflow (thread_ts meant to come from the triggering event, e.g.
    ``{{ event.thread_id }}``) opts into ``require_thread_ts`` so a blank/missing
    thread_ts — a missing var, a template typo, an upstream bug — aborts the post
    instead of landing as an orphaned, unthreaded message."""
    created = _install_fake_slack_sdk(monkeypatch)
    res = RunResult(ok=True, text="final message")
    with pytest.raises(ValueError, match="require_thread_ts"):
        slack_dispatcher(
            result=res,
            config={"channel_id": "C0MOCK00002", "thread_ts": "", "require_thread_ts": True},
            credentials={"bot_token": "xoxb-test"},
        )
    assert created == []


def test_slack_dispatcher_require_thread_ts_allows_present_thread_ts(monkeypatch) -> None:
    created = _install_fake_slack_sdk(monkeypatch)
    res = RunResult(ok=True, text="final message")
    slack_dispatcher(
        result=res,
        config={"channel_id": "C0MOCK00002", "thread_ts": "1700000000.000002", "require_thread_ts": True},
        credentials={"bot_token": "xoxb-test"},
    )
    assert created[0].posts[0]["thread_ts"] == "1700000000.000002"


def test_slack_dispatcher_require_thread_ts_defaults_to_off(monkeypatch) -> None:
    """Unset (the default) preserves the documented "blank thread_ts = new top-level
    message" behaviour — e.g. a channel digest workflow that always starts fresh."""
    created = _install_fake_slack_sdk(monkeypatch)
    res = RunResult(ok=True, text="final message")
    slack_dispatcher(
        result=res,
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    assert "thread_ts" not in created[0].posts[0]


def test_slack_dispatcher_no_footnote_omits_blocks(monkeypatch) -> None:
    """Without a footnote the payload stays flat (no ``blocks`` key)."""
    created = _install_fake_slack_sdk(monkeypatch)
    slack_dispatcher(
        result=RunResult(ok=True, text="clean response"),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    post = created[0].posts[0]
    assert post["text"] == "clean response"
    assert "blocks" not in post


def test_slack_dispatcher_footnote_ignored_without_env_var(monkeypatch) -> None:
    """When ABT_SLACK_FOOTNOTE is unset the footnote is enabled by default."""
    created = _install_fake_slack_sdk(monkeypatch)
    monkeypatch.delenv("ABT_SLACK_FOOTNOTE", raising=False)
    slack_dispatcher(
        result=RunResult(ok=True, text="agent response", footnote="Tokens used: 100 in · 5 out"),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    post = created[0].posts[0]
    assert post["text"] == "agent response"
    # Default behaviour is to include footnotes via Block Kit context block.
    assert "blocks" in post
    blocks = post["blocks"]
    context = next(b for b in blocks if b["type"] == "context")
    assert context["elements"][0]["text"] == "Tokens used: 100 in · 5 out"


def test_slack_dispatcher_footnote_goes_to_context_block(monkeypatch) -> None:
    """With ABT_SLACK_FOOTNOTE=1 the footnote appears in a context block, not in ``text``."""
    created = _install_fake_slack_sdk(monkeypatch)
    monkeypatch.setenv("ABT_SLACK_FOOTNOTE", "1")
    slack_dispatcher(
        result=RunResult(ok=True, text="agent response", footnote="Tokens used: 100 in · 5 out"),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    post = created[0].posts[0]
    assert post["text"] == "agent response"
    assert "Tokens used" not in post["text"]
    blocks = post["blocks"]
    section = next(b for b in blocks if b["type"] == "section")
    assert section["text"]["text"] == "agent response"
    context = next(b for b in blocks if b["type"] == "context")
    assert context["elements"][0]["text"] == "Tokens used: 100 in · 5 out"


@pytest.mark.parametrize("env_val", ["1", "true", "yes", "on", "True", "YES", "ON"])
def test_slack_dispatcher_footnote_env_var_truthy_values(monkeypatch, env_val) -> None:
    """ABT_SLACK_FOOTNOTE accepts 1 / true / yes / on (case-insensitive)."""
    created = _install_fake_slack_sdk(monkeypatch)
    monkeypatch.setenv("ABT_SLACK_FOOTNOTE", env_val)
    slack_dispatcher(
        result=RunResult(ok=True, text="hi", footnote="fn"),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    assert "blocks" in created[0].posts[0]


def test_slack_dispatcher_long_text_splits_into_multiple_sections(monkeypatch) -> None:
    """Text exceeding 3 000 chars is split across multiple section blocks."""
    created = _install_fake_slack_sdk(monkeypatch)
    monkeypatch.setenv("ABT_SLACK_FOOTNOTE", "1")
    long_text = "x" * 3001
    slack_dispatcher(
        result=RunResult(ok=True, text=long_text, footnote="Tokens used: 1 in · 1 out"),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    blocks = created[0].posts[0]["blocks"]
    sections = [b for b in blocks if b["type"] == "section"]
    assert len(sections) == 2
    assert len(sections[0]["text"]["text"]) == 3000
    assert len(sections[1]["text"]["text"]) == 1


def test_slack_dispatcher_long_footnote_truncated(monkeypatch) -> None:
    """Footnote text exceeding the 2 000 char context element limit is truncated."""
    created = _install_fake_slack_sdk(monkeypatch)
    monkeypatch.setenv("ABT_SLACK_FOOTNOTE", "1")
    slack_dispatcher(
        result=RunResult(ok=True, text="ok", footnote="f" * 2500),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    context = next(b for b in created[0].posts[0]["blocks"] if b["type"] == "context")
    assert len(context["elements"][0]["text"]) == 2000


@pytest.mark.parametrize("footnote_val", [None, "", "   "])
def test_slack_dispatcher_blank_footnote_treated_as_absent(monkeypatch, footnote_val) -> None:
    """Empty / whitespace-only footnotes must not produce a context block even when env var is set."""
    created = _install_fake_slack_sdk(monkeypatch)
    monkeypatch.setenv("ABT_SLACK_FOOTNOTE", "1")
    slack_dispatcher(
        result=RunResult(ok=True, text="hi", footnote=footnote_val),
        config={"channel_id": "C0MOCK00002"},
        credentials={"bot_token": "xoxb-test"},
    )
    assert "blocks" not in created[0].posts[0]


# ---------------------------------------------------------------------------
# Slack mrkdwn normalisation
# ---------------------------------------------------------------------------
#
# The dispatcher converts LLM-style Markdown to Slack's mrkdwn dialect so
# ``**bold**`` actually renders bold and bare Slack user ids become
# clickable mentions.  These tests lock in both conversions and the
# escape hatch for fenced code blocks.


class TestSlackMrkdwnNormalisation:
    def _run(self, text: str) -> dict:
        from abt.adapters.slack import slack_dispatcher

        created = []

        def _fake_webclient(*, token: str) -> _FakeClient:
            c = _FakeClient(token)
            created.append(c)
            return c

        fake = types.ModuleType("slack_sdk")
        fake.WebClient = _fake_webclient  # type: ignore[attr-defined]
        # Scoped via MonkeyPatch.context() (not a raw sys.modules[...] = assignment)
        # so the fake is reverted when this method returns — a raw assignment here
        # would leak a non-package "slack_sdk" for the rest of the pytest
        # session, breaking any later test that does a real `import slack_sdk.web...`.
        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(sys.modules, "slack_sdk", fake)
            slack_dispatcher(
                result=RunResult(ok=True, text=text, footnote=""),
                config={"channel_id": "C0MOCK00002"},
                credentials={"bot_token": "xoxb-test"},
            )
        return created[0].posts[0]

    def test_double_asterisk_bold_is_converted_to_single(self) -> None:
        post = self._run("The request was **denied** by the reviewer.")
        assert post["text"] == "The request was *denied* by the reviewer."

    def test_bare_slack_user_id_is_wrapped_in_mention(self) -> None:
        post = self._run("Denied by human reviewer U0MOCK00001, no tool was run.")
        assert "<@U0MOCK00001>" in post["text"]
        assert "by human reviewer <@U0MOCK00001>" in post["text"]

    def test_already_wrapped_mention_is_left_alone(self) -> None:
        post = self._run("Decided by <@U0MOCK00001>.")
        assert post["text"] == "Decided by <@U0MOCK00001>."

    def test_enterprise_grid_w_id_is_also_wrapped(self) -> None:
        post = self._run("Decided by W01ABCDEFGH.")
        assert "<@W01ABCDEFGH>" in post["text"]

    def test_short_token_is_not_mistaken_for_user_id(self) -> None:
        """A bare ``U2`` is way too short to be a Slack user id — must be
        left alone so we don't create garbage mentions for acronyms /
        protocol labels (``UTF8``, ``U2F``, …)."""
        post = self._run("Using U2F authentication via UTF8.")
        assert "<@" not in post["text"]

    def test_code_fence_contents_are_not_mutated(self) -> None:
        payload = "Result: **ok**\n```\n**leave me alone**\nuser=U0MOCK00001\n```\nReviewer: U0MOCK00001"
        post = self._run(payload)
        assert "Result: *ok*" in post["text"]
        assert "**leave me alone**" in post["text"]
        assert "user=U0MOCK00001" in post["text"], "user id inside fenced code must not be wrapped"
        # The id OUTSIDE the fence still gets wrapped.
        assert "Reviewer: <@U0MOCK00001>" in post["text"]

    def test_inline_code_span_contents_are_not_mutated(self) -> None:
        """Slack treats single-backtick spans as inline code.  The LLM may
        emit things like `` the `**literal**` token `` when documenting a
        string, and rewriting inside that span would corrupt the example.
        Also exercise a bare user id inside an inline span — must stay
        literal so ``UUIDs``-looking tokens aren't silently turned into
        mentions when the agent intentionally formatted them as code.
        """
        payload = (
            "Emit **bold** outside, but `**literal**` inside stays put; "
            "see reviewer `U0MOCK00001` in the audit row. Reviewer: U0MOCK00001."
        )
        post = self._run(payload)
        # Outside inline code: normal conversions apply.
        assert "Emit *bold* outside" in post["text"]
        assert "Reviewer: <@U0MOCK00001>." in post["text"]
        # Inside single-backtick spans: nothing is rewritten.
        assert "`**literal**`" in post["text"]
        assert "`U0MOCK00001`" in post["text"]

    def test_inline_code_inside_fenced_block_is_untouched(self) -> None:
        """A fenced block may itself contain single backticks (e.g. shell
        workflows).  The fenced region takes precedence over inline spans
        — the whole block is preserved verbatim.
        """
        payload = "Pre **bold**.\n```bash\necho `**keep**` && id U0MOCK00001\n```\nPost **bold**."
        post = self._run(payload)
        assert "Pre *bold*." in post["text"]
        assert "Post *bold*." in post["text"]
        # The fenced block stays verbatim, inline backticks and all.
        assert "echo `**keep**` && id U0MOCK00001" in post["text"]

    def test_at_prefixed_id_is_not_double_wrapped(self) -> None:
        """An LLM may echo ``@U06…`` (unstyled) — we leave it alone rather
        than produce ``@<@U06…>`` which Slack renders as literal text."""
        post = self._run("Mentioning @U0MOCK00001 directly.")
        # The existing ``@`` prefix prevents the bare-id match.
        assert "<@U0MOCK00001>" not in post["text"]

    def test_italic_single_asterisk_is_left_alone(self) -> None:
        """Standard Markdown ``*X*`` = italic; Slack ``*X*`` = bold.  We
        deliberately do NOT translate because any mapping would silently
        flip LLM emphasis.  Writers wanting italics should emit ``_X_``."""
        post = self._run("The *important* detail.")
        assert post["text"] == "The *important* detail."
