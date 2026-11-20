"""Tests for ``abt.integrations.slack.search``."""

from __future__ import annotations

import sys
import types

import pytest

from abt.integrations.slack.search import (
    format_slack_search_results,
    message_matches_slack_query,
    normalize_slack_match_mode,
    resolve_slack_search_match,
    search_slack_messages,
)


def test_resolve_slack_search_match_phrase() -> None:
    assert resolve_slack_search_match("docker push") == ("phrase", "docker push")


def test_resolve_slack_search_match_token() -> None:
    assert resolve_slack_search_match("docker ecr 403", match_mode="token") == (
        "token",
        ["docker", "ecr", "403"],
    )


def test_resolve_slack_search_match_token_empty_raises() -> None:
    with pytest.raises(ValueError, match="at least one token"):
        resolve_slack_search_match("  ", match_mode="token")


def test_normalize_slack_match_mode_invalid() -> None:
    with pytest.raises(ValueError, match="match_mode"):
        normalize_slack_match_mode("fuzzy")


def test_message_matches_token_all_present() -> None:
    text = "Failed docker push to ecr with 403"
    assert message_matches_slack_query(text, mode="token", payload=["docker", "ecr", "403"])


def test_message_matches_token_missing_term() -> None:
    text = "Failed docker push with 403"
    assert not message_matches_slack_query(text, mode="token", payload=["docker", "ecr", "403"])


def test_message_matches_phrase_substring() -> None:
    assert message_matches_slack_query("see docker push log", mode="phrase", payload="docker push")
    assert not message_matches_slack_query("only docker here", mode="phrase", payload="docker push")


def test_format_slack_search_results_empty() -> None:
    assert "no Slack messages found" in format_slack_search_results([])


def test_format_slack_search_results_includes_thread_ts() -> None:
    hits = [
        {
            "channel_name": "mock-channel",
            "channel_id": "C0MOCK00001",
            "author_name": "Jane",
            "message_ts": "1704220800.123456",
            "thread_ts": "1704220800.123456",
            "permalink": "https://example.slack.com/archives/C0MOCK00001/p1704220800123456",
            "content": "deployment freeze discussion",
        }
    ]
    out = format_slack_search_results(hits)
    assert "#mock-channel" in out
    assert "C0MOCK00001" in out
    assert "1704220800.123456" in out


def _fake_slack_module(
    *,
    history_messages: list | None = None,
    capture: dict[str, object] | None = None,
) -> tuple[types.ModuleType, types.ModuleType]:
    mod = types.ModuleType("slack_sdk")
    errors = types.ModuleType("slack_sdk.errors")
    cap = capture if capture is not None else {}

    class SlackApiError(Exception):
        def __init__(self, message: str = "", response: object | None = None) -> None:
            super().__init__(message)
            self.response = response

    errors.SlackApiError = SlackApiError

    class _WebClient:
        def __init__(self, token: str) -> None:
            self.token = token

        def conversations_history(self, *, channel: str, limit: int) -> dict:
            cap["history_channel"] = channel
            return {"messages": history_messages or []}

    mod.WebClient = _WebClient
    return mod, errors


def test_search_history_keyword_match(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_mod, errors_mod = _fake_slack_module(
        history_messages=[
            {"user": "U1", "text": "deployment freeze tonight", "ts": "9.9", "thread_ts": "9.9"},
        ]
    )
    monkeypatch.setitem(sys.modules, "slack_sdk", fake_mod)
    monkeypatch.setitem(sys.modules, "slack_sdk.errors", errors_mod)
    out = search_slack_messages(
        query="deployment freeze",
        channels="C0MOCK00001",
        credentials={"bot_token": "xoxb-test"},
    )
    assert "deployment freeze" in out
    assert "scanned" in out


def test_search_token_query_scattered_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_mod, errors_mod = _fake_slack_module(
        history_messages=[
            {
                "user": "U1",
                "text": "403 on ecr when pushing docker image",
                "ts": "1.1",
                "thread_ts": "1.1",
            },
            {"user": "U2", "text": "only docker mentioned", "ts": "2.2", "thread_ts": "2.2"},
        ]
    )
    monkeypatch.setitem(sys.modules, "slack_sdk", fake_mod)
    monkeypatch.setitem(sys.modules, "slack_sdk.errors", errors_mod)
    out = search_slack_messages(
        query="docker ecr 403",
        channels="C0MOCK00001",
        match_mode="token",
        credentials={"bot_token": "xoxb-test"},
        limit=5,
    )
    assert "403 on ecr" in out
    assert "only docker" not in out


def test_search_history_accepts_private_channel_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    fake_mod, errors_mod = _fake_slack_module(
        history_messages=[
            {"user": "U1", "text": "private channel note", "ts": "1.1", "thread_ts": "1.1"},
        ],
        capture=captured,
    )
    monkeypatch.setitem(sys.modules, "slack_sdk", fake_mod)
    monkeypatch.setitem(sys.modules, "slack_sdk.errors", errors_mod)
    out = search_slack_messages(
        query="private channel",
        channels="G01234567",
        credentials={"bot_token": "xoxb-test"},
    )
    assert captured.get("history_channel") == "G01234567"
    assert "private channel note" in out


def test_search_raises_when_no_channels() -> None:
    with pytest.raises(ValueError, match="channels"):
        search_slack_messages(
            query="test",
            credentials={"bot_token": "xoxb-test"},
        )


def test_search_without_channels_links_the_published_slack_tools_page() -> None:
    # A pip install has no docs/ directory, and docs/build/slack-tools.md never existed: link the published page.
    with pytest.raises(ValueError, match="channels") as exc_info:
        search_slack_messages(query="test", credentials={"bot_token": "xoxb-test"})
    assert "https://getyourguide.github.io/abt-core/reference/slack-tools/" in str(exc_info.value)


def test_search_empty_query_raises() -> None:
    with pytest.raises(ValueError, match="query"):
        search_slack_messages(query="  ", channels="C1", credentials={"bot_token": "x"})
