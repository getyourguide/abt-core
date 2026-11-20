"""Tests for ``fetch_channel_digest`` — channel digest fetching, filtering, and problem/answer separation."""

from __future__ import annotations

import sys
import types

import pytest

import abt.adapters.slack as slack_adapter
from abt.integrations.slack.channel_digest import fetch_channel_digest


def _install_fake_slack_sdk(monkeypatch: pytest.MonkeyPatch, client: object) -> None:
    mod = types.ModuleType("slack_sdk")
    errors = types.ModuleType("slack_sdk.errors")

    class SlackApiError(Exception):
        def __init__(self, error: str) -> None:
            super().__init__(error)
            self.response = {"error": error}

    errors.SlackApiError = SlackApiError
    mod.WebClient = lambda token: client
    monkeypatch.setitem(sys.modules, "slack_sdk", mod)
    monkeypatch.setitem(sys.modules, "slack_sdk.errors", errors)


class _FakeClient:
    def __init__(self, history: list[dict], replies_by_thread: dict[str, list[dict]]) -> None:
        self._history = history
        self._replies_by_thread = replies_by_thread

    def conversations_history(self, **kwargs: object) -> dict:
        return {"messages": self._history}

    def conversations_replies(self, *, channel: str, ts: str, limit: int) -> dict:
        return {"messages": self._replies_by_thread[ts]}


def test_filters_by_reaction_and_separates_thread_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    history = [
        {
            "ts": "100.1",
            "thread_ts": "100.1",
            "reply_count": 2,
            "user": "U1",
            "text": "why is the dag failing?",
            "reactions": [{"name": "morning_glow", "count": 1}],
        },
        {
            "ts": "200.1",
            "user": "U2",
            "text": "unrelated message, no reaction",
        },
    ]
    replies = {
        "100.1": {
            "messages": [
                {"ts": "100.1", "user": "U1", "text": "why is the dag failing?"},
                {"ts": "100.2", "user": "U3", "text": "restart the cluster"},
            ]
        }["messages"]
    }
    _install_fake_slack_sdk(monkeypatch, _FakeClient(history, replies))

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction=":morning_glow:",
        credentials={"bot_token": "xoxb-test"},
    )

    assert "why is the dag failing?" in out
    assert "restart the cluster" in out
    assert "unrelated message" not in out
    assert out.index("Problem") < out.index("restart the cluster")


def test_reacted_message_without_thread_has_no_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    history = [
        {
            "ts": "100.1",
            "user": "U1",
            "text": "standalone reacted message",
            "reactions": [{"name": "morning_glow", "count": 1}],
        }
    ]
    _install_fake_slack_sdk(monkeypatch, _FakeClient(history, {}))

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction="morning_glow",
        credentials={"bot_token": "xoxb-test"},
    )

    assert "standalone reacted message" in out
    assert "(none)" in out


def test_reacted_thread_reply_is_skipped_not_treated_as_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reacted reply (thread_ts set, differs from ts — e.g. broadcast to channel) has no 'main
    comment' of its own; it must not surface as a standalone digest item."""
    history = [
        {
            "ts": "100.1",
            "thread_ts": "100.1",
            "reply_count": 1,
            "user": "U1",
            "text": "the actual problem",
            "reactions": [{"name": "morning_glow"}],
        },
        {
            "ts": "100.2",
            "thread_ts": "100.1",
            "user": "U3",
            "text": "a reply that itself got reacted",
            "reactions": [{"name": "morning_glow"}],
        },
    ]
    replies = {"100.1": [{"ts": "100.2", "user": "U3", "text": "a reply that itself got reacted"}]}
    _install_fake_slack_sdk(monkeypatch, _FakeClient(history, replies))

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction="morning_glow",
        credentials={"bot_token": "xoxb-test"},
    )

    assert out.count("## Message") == 1
    assert "the actual problem" in out


def test_not_in_channel_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ErrClient:
        def conversations_history(self, **kwargs: object) -> dict:
            from slack_sdk.errors import SlackApiError

            raise SlackApiError("not_in_channel")

    _install_fake_slack_sdk(monkeypatch, _ErrClient())

    with pytest.raises(RuntimeError, match="not a member"):
        fetch_channel_digest(
            channel_id="C0MOCK00001",
            reaction="morning_glow",
            credentials={"bot_token": "xoxb-test"},
        )


def test_no_matches_returns_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_slack_sdk(monkeypatch, _FakeClient([{"ts": "1", "user": "U1", "text": "hi"}], {}))

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction="morning_glow",
        credentials={"bot_token": "xoxb-test"},
    )
    assert "no messages found" in out


class _PaginatingClient:
    """Splits *pages* across successive ``conversations.history`` calls, threading a cursor."""

    def __init__(self, pages: list[list[dict]]) -> None:
        self._pages = pages
        self.calls: list[dict] = []

    def conversations_history(self, **kwargs: object) -> dict:
        self.calls.append(dict(kwargs))
        idx = int(kwargs.get("cursor") or 0)
        messages = self._pages[idx]
        next_cursor = str(idx + 1) if idx + 1 < len(self._pages) else ""
        return {"messages": messages, "response_metadata": {"next_cursor": next_cursor}}


def test_oldest_window_paginates_across_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    page0 = [{"ts": "1", "user": "U1", "text": "first page hit", "reactions": [{"name": "morning_glow"}]}]
    page1 = [{"ts": "2", "user": "U2", "text": "second page hit", "reactions": [{"name": "morning_glow"}]}]
    client = _PaginatingClient([page0, page1])
    _install_fake_slack_sdk(monkeypatch, client)

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction="morning_glow",
        oldest="1700000000.0",
        credentials={"bot_token": "xoxb-test"},
    )

    assert "first page hit" in out
    assert "second page hit" in out
    assert client.calls[0]["oldest"] == "1700000000.0"
    assert "truncated" not in out


def test_no_oldest_scans_single_page_only(monkeypatch: pytest.MonkeyPatch) -> None:
    page0 = [{"ts": "1", "user": "U1", "text": "only page scanned", "reactions": [{"name": "morning_glow"}]}]
    page1 = [{"ts": "2", "user": "U2", "text": "never reached", "reactions": [{"name": "morning_glow"}]}]
    client = _PaginatingClient([page0, page1])
    _install_fake_slack_sdk(monkeypatch, client)

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction="morning_glow",
        credentials={"bot_token": "xoxb-test"},
    )

    assert "only page scanned" in out
    assert "never reached" not in out
    assert len(client.calls) == 1


def test_provider_lookback_hours_computes_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)
    monkeypatch.setattr(slack_adapter.time, "time", lambda: 1_700_000_000.0)

    out = slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001", "reaction": "morning_glow", "lookback_hours": 24},
    )

    assert out == "digest"
    assert captured["oldest"] == 1_700_000_000.0 - 24 * 3600


def test_provider_no_lookback_hours_passes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)

    slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001", "reaction": "morning_glow"},
    )

    assert captured["oldest"] is None


def test_provider_invalid_lookback_hours_raises() -> None:
    with pytest.raises(ValueError, match="lookback_hours"):
        slack_adapter.slack_channel_digest_provider(
            credentials={"bot_token": "xoxb-test"},
            config={"channel_id": "C0MOCK00001", "reaction": "morning_glow", "lookback_hours": -5},
        )


def test_provider_missing_bot_token_raises_clear_error() -> None:
    with pytest.raises(ValueError, match="Add a 'slack' namespace"):
        slack_adapter.slack_channel_digest_provider(
            credentials={},
            config={"channel_id": "C0MOCK00001", "reaction": "morning_glow"},
        )


def test_max_messages_caps_digest_to_most_recent_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    history = [
        {"ts": "1", "user": "U1", "text": "newest", "reactions": [{"name": "morning_glow"}]},
        {"ts": "2", "user": "U1", "text": "middle", "reactions": [{"name": "morning_glow"}]},
        {"ts": "3", "user": "U1", "text": "oldest", "reactions": [{"name": "morning_glow"}]},
    ]
    _install_fake_slack_sdk(monkeypatch, _FakeClient(history, {}))

    out = fetch_channel_digest(
        channel_id="C0MOCK00001",
        reaction="morning_glow",
        max_messages=2,
        credentials={"bot_token": "xoxb-test"},
    )

    assert out.count("## Message") == 2
    assert "newest" in out
    assert "middle" in out
    assert "oldest" not in out


def test_provider_max_messages_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)

    slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001", "reaction": "morning_glow", "max_messages": 5},
    )

    assert captured["max_messages"] == 5


def test_provider_no_max_messages_passes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)

    slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001", "reaction": "morning_glow"},
    )

    assert captured["max_messages"] is None


def test_provider_invalid_max_messages_raises() -> None:
    with pytest.raises(ValueError, match="max_messages"):
        slack_adapter.slack_channel_digest_provider(
            credentials={"bot_token": "xoxb-test"},
            config={"channel_id": "C0MOCK00001", "reaction": "morning_glow", "max_messages": 0},
        )


def test_no_reaction_includes_every_top_level_message(monkeypatch: pytest.MonkeyPatch) -> None:
    history = [
        {"ts": "1", "user": "U1", "text": "unreacted message"},
        {"ts": "2", "user": "U2", "text": "reacted message", "reactions": [{"name": "morning_glow"}]},
    ]
    _install_fake_slack_sdk(monkeypatch, _FakeClient(history, {}))

    out = fetch_channel_digest(channel_id="C0MOCK00001", credentials={"bot_token": "xoxb-test"})

    assert out.count("## Message") == 2
    assert "unreacted message" in out
    assert "reacted message" in out


def test_empty_reaction_string_behaves_like_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    history = [{"ts": "1", "user": "U1", "text": "unreacted message"}]
    _install_fake_slack_sdk(monkeypatch, _FakeClient(history, {}))

    out = fetch_channel_digest(channel_id="C0MOCK00001", reaction="", credentials={"bot_token": "xoxb-test"})

    assert "unreacted message" in out


def test_no_matches_without_reaction_uses_generic_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_slack_sdk(monkeypatch, _FakeClient([], {}))

    out = fetch_channel_digest(channel_id="C0MOCK00001", credentials={"bot_token": "xoxb-test"})

    assert out == "(no messages found)"


def test_provider_no_reaction_key_fetches_unfiltered(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)

    out = slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001"},
    )

    assert out == "digest"
    assert captured["reaction"] is None


def test_provider_limit_defaults_to_200(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)

    slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001"},
    )

    assert captured["limit"] == 200


def test_provider_custom_limit_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def _fake_fetch(**kwargs: object) -> str:
        captured.update(kwargs)
        return "digest"

    monkeypatch.setattr(slack_adapter, "fetch_channel_digest", _fake_fetch)

    slack_adapter.slack_channel_digest_provider(
        credentials={"bot_token": "xoxb-test"},
        config={"channel_id": "C0MOCK00001", "limit": 50},
    )

    assert captured["limit"] == 50


def test_provider_invalid_limit_raises() -> None:
    with pytest.raises(ValueError, match="limit"):
        slack_adapter.slack_channel_digest_provider(
            credentials={"bot_token": "xoxb-test"},
            config={"channel_id": "C0MOCK00001", "limit": 0},
        )


def test_fetch_channel_digest_rejects_non_positive_max_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_slack_sdk(monkeypatch, _FakeClient([], {}))

    with pytest.raises(ValueError, match="max_messages"):
        fetch_channel_digest(channel_id="C0MOCK00001", max_messages=0, credentials={"bot_token": "xoxb-test"})
