"""Slack references people paste into a prompt: conversation ids, message permalinks, timestamps."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

# C public, G private, D direct message, W enterprise-shared: an uppercase letter then at least 8 uppercase letters or digits.
_CONVERSATION_ID = re.compile(r"[A-Z][A-Z0-9]{8,}")
_TS = re.compile(r"\d{10}\.\d{1,6}")
_P_VALUE = re.compile(r"p(\d{10})(\d{6})")
_ARCHIVE_PATH = re.compile(r"/archives/([A-Z][A-Z0-9]{8,})(?:/p(\d{10})(\d{6}))?")


def is_conversation_id(value: str) -> bool:
    return _CONVERSATION_ID.fullmatch(value.strip()) is not None


def _permalink_parts(text: str) -> tuple[str, str | None] | None:
    """``(conversation id, thread ts)`` from an archive permalink, or None when *text* is not one.

    A permalink to a reply carries its parent in ``?thread_ts=``; the ``p…`` value alone would name the reply.
    """
    if "://" not in text:
        return None
    parsed = urlparse(text)
    match = _ARCHIVE_PATH.search(parsed.path)
    if not match:
        return None
    thread = parse_qs(parsed.query).get("thread_ts", [""])[0]
    if _TS.fullmatch(thread):
        return match.group(1), thread
    return match.group(1), f"{match.group(2)}.{match.group(3)}" if match.group(2) else None


def resolve_conversation_id(value: str, *, name: str = "channel") -> str:
    """A conversation id from an id or an archive permalink; names are refused because the API needs ids."""
    text = value.strip()
    if not text:
        raise ValueError(f"{name} must not be empty.")
    if parts := _permalink_parts(text):
        return parts[0]
    if is_conversation_id(text):
        return text
    raise ValueError(
        f"{name} {text!r} is not a conversation id. Pass the id (C… public, G… private, D… direct), "
        "found in a message permalink as /archives/<ID>/…; channel names such as #general are not accepted."
    )


def resolve_thread_ts(value: str) -> str:
    """A thread timestamp from ``1712345678.123456``, the ``p1712345678123456`` form or a message permalink."""
    text = value.strip()
    if _TS.fullmatch(text):
        return text
    if match := _P_VALUE.fullmatch(text):
        return f"{match.group(1)}.{match.group(2)}"
    if (parts := _permalink_parts(text)) and parts[1]:
        return parts[1]
    raise ValueError(
        f"thread_ts {text!r} is not a Slack timestamp. Use the form 1712345678.123456 (10 digits, dot, up to 6 digits); "
        "a permalink's p1712345678123456 is the same value without the dot."
    )


def resolve_thread_target(channel_id: str, thread_ts: str) -> tuple[str, str]:
    """``(conversation id, thread ts)`` from the two tool arguments; either may instead carry a message permalink."""
    channel_text, ts_text = channel_id.strip(), thread_ts.strip()
    channel = resolve_conversation_id(channel_text, name="channel_id")
    if ts_text:
        return channel, resolve_thread_ts(ts_text)
    parts = _permalink_parts(channel_text)
    if parts and parts[1]:
        return channel, parts[1]
    raise ValueError("thread_ts is required unless channel_id is a message permalink (…/archives/<ID>/p<digits>).")


def iso_to_slack_ts(value: str | None, *, name: str) -> str | None:
    """Slack ``oldest``/``latest`` value from an ISO-8601 date or datetime (UTC when no zone is given)."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"{name} {text!r} is not an ISO-8601 time. Use for example 2026-11-01 or 2026-11-01T09:30:00Z."
        ) from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"{moment.timestamp():.6f}"


def parse_window(after: str | None, before: str | None) -> tuple[str | None, str | None]:
    """``(oldest, latest)`` Slack timestamps for an ISO ``after``/``before`` pair; an inverted window is an error."""
    oldest = iso_to_slack_ts(after, name="after")
    latest = iso_to_slack_ts(before, name="before")
    if oldest and latest and float(oldest) >= float(latest):
        raise ValueError(f"after ({after}) must be earlier than before ({before}).")
    return oldest, latest


def format_ts(ts: object) -> str:
    """``2026-11-08 13:03Z`` for a Slack timestamp; the raw value when it cannot be read."""
    try:
        return datetime.fromtimestamp(float(str(ts)), tz=UTC).strftime("%Y-%m-%d %H:%MZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(ts)


def ts_date(ts: object) -> str:
    return format_ts(ts)[:10]
