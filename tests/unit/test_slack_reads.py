"""Tests for the Slack read paths behind the tools: thread view, channel history and search."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from abt.integrations.slack.history import fetch_slack_channel_history
from abt.integrations.slack.search import search_slack_messages
from abt.integrations.slack.thread import extract_message_text, fetch_slack_thread_view

_CREDS = {"bot_token": "xoxb-test"}
_USER_CREDS = {"bot_token": "xoxb-test", "user_token": "xoxp-test"}
_CH = "C0123456789"
_PARENT = "1712345678.000100"


class _Api(Exception):
    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.response = {"error": error}


class _Client:
    """Records every call; ``pages`` are served in order for the history/replies endpoints."""

    def __init__(self, pages: list[dict[str, Any]], *, fail_on_page: int | None = None, fail_with: str = "") -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []
        self.fail_on_page = fail_on_page
        self.fail_with = fail_with
        self.search_response: dict[str, Any] = {}

    def _next(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        index = len(self.calls)
        self.calls.append(kwargs)
        if self.fail_on_page is not None and index >= self.fail_on_page:
            raise _Api(self.fail_with)
        return self.pages[min(index, len(self.pages) - 1)]

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return self._next(kwargs)

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        return self._next(kwargs)

    def users_info(self, *, user: str) -> dict[str, Any]:
        return {"user": {"real_name": {"U1": "Ada", "U2": "Grace"}.get(user, user)}}

    def search_messages(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return self.search_response


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(client: _Client) -> _Client:
        sdk = types.ModuleType("slack_sdk")
        sdk.WebClient = lambda token: client  # type: ignore[attr-defined]
        errors = types.ModuleType("slack_sdk.errors")
        errors.SlackApiError = _Api  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "slack_sdk", sdk)
        monkeypatch.setitem(sys.modules, "slack_sdk.errors", errors)
        return client

    return _install


def _msg(ts: str, text: str, user: str = "U1", **extra: Any) -> dict[str, Any]:
    return {"ts": ts, "text": text, "user": user, **extra}


def _page(messages: list[dict[str, Any]], cursor: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"messages": messages, "has_more": bool(cursor)}
    if cursor:
        out["response_metadata"] = {"next_cursor": cursor}
    return out


# --- message text ----------------------------------------------------------------------------------


def test_text_repeated_in_blocks_and_attachments_is_kept_once() -> None:
    msg = {
        "text": "Deploy failed on checkout",
        "attachments": [{"fallback": "Deploy failed on checkout", "text": "Deploy failed"}],
        "blocks": [{"type": "rich_text", "elements": [{"type": "text", "text": "Deploy failed on checkout"}]}],
    }
    assert extract_message_text(msg) == "Deploy failed on checkout"


def test_distinct_attachment_content_is_still_included() -> None:
    msg = {"text": "Alert", "attachments": [{"text": "p99 latency 2.4s"}]}
    assert extract_message_text(msg) == "Alert\np99 latency 2.4s"


# --- thread view -----------------------------------------------------------------------------------


def test_thread_view_shows_time_names_and_resolves_mentions(install) -> None:
    client = install(_Client([_page([_msg(_PARENT, "hi <@U2>"), _msg("1712345700.000200", "ok", user="U2")])]))
    out = fetch_slack_thread_view(channel_id=_CH, thread_ts=_PARENT, credentials=_CREDS)
    assert "[2024-04-05 19:34Z] Ada (U1): hi @Grace" in out
    assert "Grace (U2): ok" in out
    assert "2 message(s) shown" in out
    assert client.calls == [{"channel": _CH, "ts": _PARENT, "limit": 100}]


def test_thread_view_accepts_a_permalink_alone(install) -> None:
    client = install(_Client([_page([_msg(_PARENT, "hi")])]))
    link = f"https://t.slack.com/archives/{_CH}/p1712345678000100"
    fetch_slack_thread_view(channel_id=link, thread_ts="", credentials=_CREDS)
    assert client.calls[0]["ts"] == _PARENT


def test_a_long_thread_ends_with_the_cursor_and_the_next_page_does_not_repeat_the_parent(install) -> None:
    client = install(
        _Client(
            [
                _page([_msg(_PARENT, "first"), _msg("1712345700.000200", "second")], cursor="CUR1"),
                _page([_msg(_PARENT, "first"), _msg("1712345800.000300", "third")]),
            ]
        )
    )
    first = fetch_slack_thread_view(channel_id=_CH, thread_ts=_PARENT, limit=2, credentials=_CREDS)
    assert 'cursor="CUR1"' in first
    second = fetch_slack_thread_view(channel_id=_CH, thread_ts=_PARENT, limit=2, cursor="CUR1", credentials=_CREDS)
    assert "third" in second
    assert "Ada (U1): first" not in second
    assert "1 message(s) shown" in second
    assert client.calls[1]["cursor"] == "CUR1"
    assert "cursor" not in client.calls[0]


def test_thread_view_lists_attached_file_names(install) -> None:
    install(_Client([_page([_msg(_PARENT, "see", files=[{"name": "trace.png"}])])]))
    out = fetch_slack_thread_view(channel_id=_CH, thread_ts=_PARENT, credentials=_CREDS)
    assert "[files: trace.png]" in out


def test_thread_view_error_carries_the_hint(install) -> None:
    install(_Client([{}], fail_on_page=0, fail_with="thread_not_found"))
    with pytest.raises(RuntimeError, match="thread_not_found. Hint: no message with that thread_ts"):
        fetch_slack_thread_view(channel_id=_CH, thread_ts=_PARENT, credentials=_CREDS)


# --- channel history -------------------------------------------------------------------------------


def test_history_is_shown_oldest_first_with_thread_pointers(install) -> None:
    client = install(
        _Client(
            [
                _page(
                    [_msg("1712345800.000300", "newer"), _msg(_PARENT, "older", reply_count=2, thread_ts=_PARENT)],
                    cursor="OLD",
                )
            ]
        )
    )
    out = fetch_slack_channel_history(channel=_CH, limit=2, credentials=_CREDS)
    assert out.index("older") < out.index("newer")
    assert f"[2 replies · thread_ts={_PARENT}]" in out
    assert 'cursor="OLD"' in out
    assert client.calls == [{"channel": _CH, "limit": 2}]


def test_history_sends_bounds_and_cursor_only_when_set(install) -> None:
    client = install(_Client([_page([_msg(_PARENT, "x")])]))
    fetch_slack_channel_history(channel=_CH, after="2026-11-01", before="2026-11-02", cursor="C", credentials=_CREDS)
    assert client.calls[0] == {
        "channel": _CH,
        "limit": 30,
        "oldest": "1793491200.000000",
        "latest": "1793577600.000000",
        "cursor": "C",
    }


def test_history_of_an_empty_window_says_so(install) -> None:
    install(_Client([_page([])]))
    out = fetch_slack_channel_history(channel=_CH, after="2026-11-01", credentials=_CREDS)
    assert out == f"(no messages in {_CH} between 2026-11-01 and now)"


def test_history_rejects_inverted_windows_and_bad_limits() -> None:
    with pytest.raises(ValueError, match="earlier than"):
        fetch_slack_channel_history(channel=_CH, after="2026-11-02", before="2026-11-01", credentials=_CREDS)
    with pytest.raises(ValueError, match="between 1 and 100"):
        fetch_slack_channel_history(channel=_CH, limit=101, credentials=_CREDS)


def test_history_error_names_the_tool_and_the_fix(install) -> None:
    install(_Client([{}], fail_on_page=0, fail_with="not_in_channel"))
    with pytest.raises(RuntimeError, match=r"slack_channel_history: .*not_in_channel.*/invite"):
        fetch_slack_channel_history(channel=_CH, credentials=_CREDS)


# --- search ----------------------------------------------------------------------------------------


def test_a_search_without_hits_reports_how_much_was_read(install) -> None:
    install(_Client([_page([_msg("1712345678.000100", "unrelated")])]))
    out = search_slack_messages(query="outage", channels=_CH, credentials=_CREDS)
    assert out.startswith("(no matching messages)")
    assert "[Coverage]" in out
    assert f"{_CH}: 1 message(s) scanned" in out
    assert "start of channel history reached" in out
    assert "replies inside threads are not searched" in out


def test_search_pages_through_history_until_it_has_enough_hits(install) -> None:
    client = install(
        _Client(
            [
                _page([_msg("1712345900.000100", "noise")], cursor="P2"),
                _page([_msg("1712345800.000100", "the outage began")], cursor="P3"),
                _page([_msg("1712345700.000100", "outage over")]),
            ]
        )
    )
    out = search_slack_messages(query="outage", channels=_CH, limit=2, credentials=_CREDS)
    assert out.count("## #") == 2
    assert [c.get("cursor") for c in client.calls] == [None, "P2", "P3"]


def test_search_stops_at_its_page_budget_and_says_older_messages_exist(install) -> None:
    client = install(_Client([_page([_msg("1712345900.000100", "noise")], cursor="MORE")]))
    out = search_slack_messages(query="outage", channels=_CH, credentials=_CREDS)
    assert len(client.calls) == 5
    assert "older messages exist" in out


def test_search_matches_bot_posts_that_keep_their_text_in_attachments(install) -> None:
    install(
        _Client(
            [
                _page(
                    [
                        {
                            "ts": "1712345678.000100",
                            "bot_id": "B1",
                            "attachments": [{"text": "monitor checkout is ALERT"}],
                        }
                    ]
                )
            ]
        )
    )
    out = search_slack_messages(query="checkout is alert", channels=_CH, credentials=_CREDS)
    assert "monitor checkout is ALERT" in out
    assert "bot:B1" in out


def test_a_rate_limit_after_some_hits_returns_them_with_the_reason(install) -> None:
    install(
        _Client(
            [_page([_msg("1712345800.000100", "outage here")], cursor="P2")], fail_on_page=1, fail_with="ratelimited"
        )
    )
    out = search_slack_messages(query="outage", channels=_CH, limit=5, credentials=_CREDS)
    assert "outage here" in out
    assert "ratelimited" in out
    assert "not fully scanned" in out


def test_a_search_where_every_channel_fails_raises(install) -> None:
    install(_Client([{}], fail_on_page=0, fail_with="not_in_channel"))
    with pytest.raises(RuntimeError, match="slack_search: .*not_in_channel"):
        search_slack_messages(query="x", channels=_CH, credentials=_CREDS)


def test_search_sends_the_time_window_to_history(install) -> None:
    client = install(_Client([_page([])]))
    search_slack_messages(query="x", channels=_CH, after="2026-11-01", before="2026-11-02", credentials=_CREDS)
    assert client.calls[0]["oldest"] == "1793491200.000000"
    assert client.calls[0]["latest"] == "1793577600.000000"


def test_more_channels_than_the_scan_budget_are_refused_not_dropped() -> None:
    ids = ",".join(f"C01234567{n}0" for n in range(4))
    with pytest.raises(ValueError, match="at most 3"):
        search_slack_messages(query="x", channels=ids, credentials=_CREDS)


def test_a_user_token_enables_workspace_search_without_channels(install) -> None:
    client = install(_Client([]))
    client.search_response = {
        "messages": {
            "total": 7,
            "matches": [
                {
                    "channel": {"id": _CH, "name": "incidents"},
                    "user": "U1",
                    "username": "ada",
                    "ts": "1793523600.000100",
                    "text": "outage postmortem",
                    "permalink": f"https://t.slack.com/archives/{_CH}/p1712345678000100",
                }
            ],
        }
    }
    out = search_slack_messages(query="outage", limit=5, after="2026-11-01", credentials=_USER_CREDS)
    assert client.calls == [{"query": "outage after:2026-10-31", "count": 5, "sort": "timestamp", "sort_dir": "desc"}]
    assert "## #incidents" in out
    assert "(showing 1/7 hits)" in out
    assert "workspace search" in out


def test_without_channels_or_a_user_token_the_error_says_what_to_configure() -> None:
    with pytest.raises(ValueError, match="user_token"):
        search_slack_messages(query="x", credentials=_CREDS)


def test_skipped_channels_appear_next_to_the_hits_that_were_found(install) -> None:
    pages = [_page([_msg("1712345800.000100", "outage here")], cursor="P2"), _page([])]
    client = install(_Client(pages, fail_on_page=1, fail_with="ratelimited"))
    out = search_slack_messages(query="outage", channels="C0123456781,C0123456782", limit=5, credentials=_CREDS)
    assert "outage here" in out
    assert "- C0123456782: not fully scanned: not scanned: stopped after Slack rate limited" in out
    assert len(client.calls) == 2


def test_a_channel_given_twice_is_scanned_once(install) -> None:
    client = install(_Client([_page([_msg("1712345800.000100", "outage here")])]))
    link = f"https://t.slack.com/archives/{_CH}/p1712345678000100"
    out = search_slack_messages(query="outage", channels=f"{_CH},{link}", credentials=_CREDS)
    assert len(client.calls) == 1
    assert out.count("## #") == 1


def test_workspace_search_widens_the_window_to_whole_days(install) -> None:
    """search.messages' after:/before: exclude the day they name; "on or after 11-08" must still include 11-08."""
    client = install(_Client([]))
    client.search_response = {"messages": {"matches": []}}
    search_slack_messages(
        query="x", after="2026-11-08T09:00:00Z", before="2026-11-10T00:00:00Z", credentials=_USER_CREDS
    )
    assert client.calls[0]["query"] == "x after:2026-11-07 before:2026-11-10"
    search_slack_messages(query="x", before="2026-11-10T09:00:00Z", credentials=_USER_CREDS)
    assert client.calls[1]["query"] == "x before:2026-11-11"


def test_workspace_search_trims_hits_back_to_the_exact_bounds(install) -> None:
    """The query is widened to whole days; a hit outside the requested hours must not be reported as inside."""
    client = install(_Client([]))

    def match(ts: str, text: str) -> dict[str, Any]:
        return {"channel": {"id": _CH, "name": "ops"}, "ts": ts, "text": text, "user": "U1", "username": "ada"}

    client.search_response = {
        "messages": {
            "total": 3,
            "matches": [
                match("1793523600.000100", "inside"),  # 2026-11-01 09:00Z
                match("1793505600.000100", "before the window"),  # 2026-11-01 04:00Z
                match("1793563200.000100", "after the window"),  # 2026-11-01 20:00Z
            ],
        }
    }
    out = search_slack_messages(
        query="x", after="2026-11-01T08:00:00Z", before="2026-11-01T12:00:00Z", credentials=_USER_CREDS
    )
    assert "inside" in out
    assert "before the window" not in out
    assert "after the window" not in out
    assert "hits)" not in out


@pytest.mark.parametrize("path", ["history", "workspace"])
def test_an_inverted_window_is_refused_before_any_call(install, path: str) -> None:
    client = install(_Client([_page([])]))
    channels, creds = (_CH, _CREDS) if path == "history" else (None, _USER_CREDS)
    with pytest.raises(ValueError, match="must be earlier than"):
        search_slack_messages(query="x", channels=channels, after="2026-11-02", before="2026-11-01", credentials=creds)
    assert client.calls == []
