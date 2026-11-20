"""Tests for ``abt.integrations.slack.refs``: ids, permalinks and timestamps that people paste into a prompt."""

from __future__ import annotations

import pytest

from abt.integrations.slack.refs import (
    format_ts,
    iso_to_slack_ts,
    resolve_conversation_id,
    resolve_thread_target,
    resolve_thread_ts,
)

_LINK = "https://team.slack.com/archives/C0123456789/p1712345678123456"


@pytest.mark.parametrize(
    "value", ["C0123456789", " C0123456789 ", _LINK, _LINK + "?thread_ts=1712300000.000100&cid=C0123456789"]
)
def test_conversation_id_from_id_or_permalink(value: str) -> None:
    assert resolve_conversation_id(value) == "C0123456789"


@pytest.mark.parametrize("value", ["#general", "general", "engineering", "incidents", "C123", "https://example.com/x"])
def test_channel_names_and_junk_are_refused_with_what_to_pass(value: str) -> None:
    with pytest.raises(ValueError, match="not a conversation id"):
        resolve_conversation_id(value, name="channel_id")


def test_thread_ts_forms() -> None:
    assert resolve_thread_ts("1712345678.123456") == "1712345678.123456"
    assert resolve_thread_ts("p1712345678123456") == "1712345678.123456"
    assert resolve_thread_ts(_LINK) == "1712345678.123456"


def test_a_reply_permalink_resolves_to_its_parent_thread() -> None:
    reply = _LINK.replace("1712345678123456", "1712399999000001") + "?thread_ts=1712345678.123456&cid=C0123456789"
    assert resolve_thread_target(reply, "") == ("C0123456789", "1712345678.123456")


def test_thread_target_needs_a_timestamp_somewhere() -> None:
    assert resolve_thread_target(_LINK, "") == ("C0123456789", "1712345678.123456")
    with pytest.raises(ValueError, match="thread_ts is required"):
        resolve_thread_target("C0123456789", "")
    with pytest.raises(ValueError, match="not a Slack timestamp"):
        resolve_thread_ts("yesterday")


def test_iso_bounds_are_utc_when_no_zone_is_given() -> None:
    assert iso_to_slack_ts("2026-11-01", name="after") == "1793491200.000000"
    assert iso_to_slack_ts("2026-11-01T02:00:00+02:00", name="after") == "1793491200.000000"
    assert iso_to_slack_ts("  ", name="after") is None
    with pytest.raises(ValueError, match="after 'last week' is not an ISO-8601 time"):
        iso_to_slack_ts("last week", name="after")


def test_format_ts_falls_back_to_the_raw_value() -> None:
    assert format_ts("1793491200.000100") == "2026-11-01 00:00Z"
    assert format_ts("garbage") == "garbage"
