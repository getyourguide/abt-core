"""Tests for ``fetch_slack_thread`` API error handling."""

from __future__ import annotations

import sys
import types

import pytest

from abt.integrations.slack import thread as thread_module
from abt.integrations.slack.thread import fetch_slack_thread


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero the retry base delay so thread_not_found retry tests don't incur real
    tenacity sleeps (~0.9s/test otherwise)."""
    monkeypatch.setattr(thread_module, "_THREAD_NOT_FOUND_RETRY_BASE_DELAY_SECONDS", 0.0)


def test_fetch_slack_thread_not_in_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = types.ModuleType("slack_sdk")
    errors = types.ModuleType("slack_sdk.errors")

    class SlackApiError(Exception):
        def __init__(self) -> None:
            super().__init__("not_in_channel")
            self.response = {"error": "not_in_channel"}

    errors.SlackApiError = SlackApiError

    class _WebClient:
        def __init__(self, token: str) -> None:
            self.token = token

        def conversations_replies(self, **kwargs: object) -> dict:
            raise SlackApiError()

    mod.WebClient = _WebClient
    monkeypatch.setitem(sys.modules, "slack_sdk", mod)
    monkeypatch.setitem(sys.modules, "slack_sdk.errors", errors)

    with pytest.raises(RuntimeError, match="not a member"):
        fetch_slack_thread(
            channel_id="G01234567",
            thread_ts="1712345678.123456",
            credentials={"bot_token": "xoxb-test"},
        )


def _install_fake_slack_sdk(monkeypatch: pytest.MonkeyPatch, client: object) -> type[Exception]:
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
    return SlackApiError


def test_fetch_slack_thread_retries_transient_thread_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """A brand-new top-level message can race Slack's own read-after-write window for
    ``conversations.replies`` — the fetch must retry ``thread_not_found``
    instead of immediately giving up."""
    calls = {"count": 0}

    class _WebClient:
        def conversations_replies(self, **kwargs: object) -> dict:
            calls["count"] += 1
            if calls["count"] < 3:
                raise SlackApiError("thread_not_found")
            return {"messages": [{"user": "U1", "text": "hello"}]}

    SlackApiError = _install_fake_slack_sdk(monkeypatch, _WebClient())

    out = fetch_slack_thread(
        channel_id="C0MOCK00001",
        thread_ts="1712345678.123456",
        credentials={"bot_token": "xoxb-test"},
    )

    assert calls["count"] == 3
    assert "hello" in out


def test_fetch_slack_thread_gives_up_after_persistent_thread_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"count": 0}

    class _WebClient:
        def conversations_replies(self, **kwargs: object) -> dict:
            calls["count"] += 1
            raise SlackApiError("thread_not_found")

    SlackApiError = _install_fake_slack_sdk(monkeypatch, _WebClient())

    with pytest.raises(RuntimeError, match="thread_not_found"):
        fetch_slack_thread(
            channel_id="C0MOCK00001",
            thread_ts="1712345678.123456",
            credentials={"bot_token": "xoxb-test"},
        )
    assert calls["count"] == 3


def test_fetch_slack_thread_does_not_retry_non_transient_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """``not_in_channel`` etc. won't resolve on retry — fail on the first attempt."""
    calls = {"count": 0}

    class _WebClient:
        def conversations_replies(self, **kwargs: object) -> dict:
            calls["count"] += 1
            raise SlackApiError("not_in_channel")

    SlackApiError = _install_fake_slack_sdk(monkeypatch, _WebClient())

    with pytest.raises(RuntimeError, match="not a member"):
        fetch_slack_thread(
            channel_id="C0MOCK00001",
            thread_ts="1712345678.123456",
            credentials={"bot_token": "xoxb-test"},
        )
    assert calls["count"] == 1
