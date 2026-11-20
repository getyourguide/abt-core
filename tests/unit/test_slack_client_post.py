"""Tests for Slack error steering, name lookup and the post choke point."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from abt.integrations._resilience import IntegrationError
from abt.integrations.slack.client import format_slack_error, resolve_user_names
from abt.integrations.slack.post import post_slack_message

_CREDS = {"bot_token": "xoxb-test"}


class _Err(Exception):
    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__("slack")
        self.response = response


@pytest.mark.parametrize(
    ("code", "needle"),
    [
        ("not_in_channel", "/invite"),
        ("thread_not_found", "thread_ts"),
        ("invalid_auth", "profiles.yaml"),
        ("ratelimited", "do not retry in a loop"),
        ("is_archived", "archived"),
    ],
)
def test_error_codes_carry_a_hint_the_model_can_act_on(code: str, needle: str) -> None:
    out = format_slack_error(_Err({"error": code}), context="conversations.replies(C1)")
    assert out.startswith(f"conversations.replies(C1): {code}")
    assert needle in out


def test_missing_scope_names_the_scope_slack_reports() -> None:
    out = format_slack_error(_Err({"error": "missing_scope", "needed": "channels:history"}), context="x")
    assert "Needed scope: channels:history" in out


def test_an_unknown_code_is_passed_through_unchanged() -> None:
    assert format_slack_error(_Err({"error": "weird_new_error"}), context="x") == "x: weird_new_error"


class _Users:
    def __init__(self, fail_with: str | None = None) -> None:
        self.calls: list[str] = []
        self.fail_with = fail_with

    def users_info(self, *, user: str) -> dict[str, Any]:
        self.calls.append(user)
        if self.fail_with:
            raise _Err({"error": self.fail_with})
        return {"user": {"real_name": f"Name {user}", "profile": {"display_name": ""}}}


def test_names_are_looked_up_once_per_id() -> None:
    client = _Users()
    assert resolve_user_names(client, ["U1", "U2", "U1"]) == {"U1": "Name U1", "U2": "Name U2"}
    assert client.calls == ["U1", "U2"]


def test_placeholder_author_ids_are_not_looked_up() -> None:
    client = _Users()
    assert resolve_user_names(client, ["unknown", "bot:B1", "", "U1"]) == {"U1": "Name U1"}
    assert client.calls == ["U1"]


def test_a_token_without_users_read_stops_after_the_first_failure_and_never_raises() -> None:
    client = _Users(fail_with="missing_scope")
    assert resolve_user_names(client, ["U1", "U2", "U3"]) == {}
    assert client.calls == ["U1"]


class _SlackResponse:
    """Like slack_sdk's SlackResponse: a mapping that is not a dict."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)


def _fake_post_client(monkeypatch: pytest.MonkeyPatch, *, error: Exception | None = None) -> list[dict[str, Any]]:
    posted: list[dict[str, Any]] = []

    class _WebClient:
        def __init__(self, token: str) -> None:
            self.token = token

        def chat_postMessage(self, **kwargs: Any) -> _SlackResponse:
            if error:
                raise error
            posted.append(kwargs)
            return _SlackResponse({"ts": "1712345678.000200"})

    mod = types.ModuleType("slack_sdk")
    mod.WebClient = _WebClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "slack_sdk", mod)
    return posted


def test_post_reports_the_ts_from_a_slack_response_that_is_not_a_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    posted = _fake_post_client(monkeypatch)
    out = post_slack_message(channel="C0123456789", text=" hello ", credentials=_CREDS)
    assert posted == [{"channel": "C0123456789", "text": "hello"}]
    assert "ts=1712345678.000200" in out
    assert "thread_ts=1712345678.000200" in out


def test_a_reply_names_the_thread_it_went_to(monkeypatch: pytest.MonkeyPatch) -> None:
    posted = _fake_post_client(monkeypatch)
    out = post_slack_message(channel="C0123456789", text="re", thread_ts="p1712300000000100", credentials=_CREDS)
    assert posted[0]["thread_ts"] == "1712300000.000100"
    assert out.startswith("Reply posted to C0123456789 in thread 1712300000.000100")


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("<!channel> hi", "broadcast mention"),
        ("see <!here|here>", "broadcast mention"),
        ("x" * 40_001, "at most 40000"),
    ],
)
def test_posts_that_must_not_reach_slack_are_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch, text: str, needle: str
) -> None:
    posted = _fake_post_client(monkeypatch)
    with pytest.raises(ValueError, match=needle):
        post_slack_message(channel="C0123456789", text=text, credentials=_CREDS)
    assert posted == []


def test_mentioning_one_person_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    posted = _fake_post_client(monkeypatch)
    post_slack_message(channel="C0123456789", text="<@U0123456789> done", credentials=_CREDS)
    assert len(posted) == 1


def test_a_channel_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_post_client(monkeypatch)
    with pytest.raises(ValueError, match="not a conversation id"):
        post_slack_message(channel="#general", text="hi", credentials=_CREDS)


def test_a_slack_failure_carries_the_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_post_client(monkeypatch, error=_Err({"error": "is_archived"}))
    with pytest.raises(IntegrationError, match="archived"):
        post_slack_message(channel="C0123456789", text="hi", credentials=_CREDS)
