"""Slack channel digest — optionally filtered by reaction/time window/count, thread replies kept separate from the parent."""

from __future__ import annotations

from typing import Any

from abt.integrations._credentials import resolve_credentials
from abt.integrations.slack.client import (
    format_slack_error,
    require_bot_token,
    slack_client,
)
from abt.integrations.slack.thread import extract_message_text, message_author

_HISTORY_PAGE_SIZE = 200
_THREAD_REPLY_LIMIT = 200
#: Bound on pagination when a time window (``oldest``) narrows the scan — keeps a cron-triggered
#: digest bounded even on a very active channel, instead of paging back to the start of history.
_MAX_HISTORY_PAGES_WINDOWED = 10


def _reaction_names(message: dict[str, Any]) -> set[str]:
    return {str(r.get("name", "") or "") for r in message.get("reactions") or [] if isinstance(r, dict)}


def _ts_param(value: str | float | None) -> str | None:
    """Normalise a Slack timestamp param, treating ``None``/``""`` as "not set" (but keeping ``0``)."""
    if value is None or value == "":
        return None
    return str(value)


def _render_digest(items: list[dict[str, Any]], *, truncated: bool, reaction: str | None) -> str:
    if not items:
        base = "(no messages found with that reaction)" if reaction else "(no messages found)"
        if truncated:
            base += "\n\n(history scan truncated before any match was found — narrow the time window or reaction)"
        return base
    blocks: list[str] = []
    for i, item in enumerate(items, start=1):
        lines = [
            f"## Message {i}",
            "**Problem:**",
            f"[{item['author']}] {item['problem']}",
            "",
        ]
        replies = item["replies"]
        if replies:
            lines.append("**Thread replies:**")
            lines.extend(f"- [{r['author']}] {r['text']}" for r in replies)
        else:
            lines.append("**Thread replies:** (none)")
        blocks.append("\n".join(lines))
    out = "\n\n".join(blocks)
    if truncated:
        out += "\n\n(history scan truncated — narrow the time window or reaction to see older matches)"
    return out


def _scan_history(
    client: Any,
    *,
    channel_id: str,
    page_size: int,
    oldest: str | None,
    latest: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(messages, truncated)``. Paginates only when *oldest* narrows the scan to a time window."""
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    max_pages = _MAX_HISTORY_PAGES_WINDOWED if oldest else 1
    for _ in range(max_pages):
        kwargs: dict[str, Any] = {"channel": channel_id, "limit": page_size}
        if oldest:
            kwargs["oldest"] = oldest
        if latest:
            kwargs["latest"] = latest
        if cursor:
            kwargs["cursor"] = cursor
        response = client.conversations_history(**kwargs)
        batch = response.get("messages", [])
        if isinstance(batch, list):
            messages.extend(batch)
        cursor = (response.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            return messages, False
    return messages, True


def fetch_channel_digest(
    *,
    channel_id: str,
    reaction: str | None = None,
    limit: int = _HISTORY_PAGE_SIZE,
    oldest: str | float | None = None,
    latest: str | float | None = None,
    max_messages: int | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Fetch channel messages, each item separating the parent (problem) from thread replies (answers).

    All filters are optional and independent — combine any subset, or omit all of them to dump the
    whole scanned window as a plain channel digest:

    *reaction* restricts matches to messages carrying this emoji. Omit (or pass ``None``/``""``) to
    include every top-level message in the scanned window, unfiltered.

    Only top-level messages (no thread, or a thread parent) become digest items — a message that is
    itself a thread reply (broadcast to the channel) is skipped, since it has no "main comment" of
    its own to anchor an item.

    *oldest*/*latest* are Slack timestamps (seconds since epoch, ``str`` or ``float``) bounding the
    scan window — pass *oldest* to run this repeatedly on a schedule (e.g. cron) without re-scanning
    the whole channel each time. Without *oldest*, only the single most-recent history page is
    scanned (existing behaviour, capped at *limit*).

    *max_messages* caps the number of digest items (most-recent-first, matching Slack's history
    order) — unset means unbounded. This is a result cap, distinct from *limit* (the page size of
    each ``conversations.history`` call).
    """
    channel_id = channel_id.strip()
    reaction = (reaction or "").strip().strip(":") or None
    if not channel_id:
        raise ValueError("channel_id is required")
    if max_messages is not None and max_messages <= 0:
        raise ValueError(f"max_messages must be positive, got {max_messages!r}")

    creds = resolve_credentials(credentials, "slack")
    token = require_bot_token(creds, context="slack_channel_digest")

    try:
        from slack_sdk.errors import SlackApiError
    except ImportError:
        SlackApiError = Exception  # type: ignore[misc, assignment]

    client = slack_client(token)
    try:
        parsed_limit = int(limit)
    except (TypeError, ValueError):
        parsed_limit = _HISTORY_PAGE_SIZE
    cap = max(1, min(parsed_limit, _HISTORY_PAGE_SIZE))
    oldest_str = _ts_param(oldest)
    latest_str = _ts_param(latest)
    try:
        messages, truncated = _scan_history(
            client,
            channel_id=channel_id,
            page_size=cap,
            oldest=oldest_str,
            latest=latest_str,
        )
    except SlackApiError as exc:
        err = format_slack_error(exc, context=f"conversations.history({channel_id})")
        if "not_in_channel" in err:
            raise RuntimeError(
                f"slack_channel_digest: bot is not a member of {channel_id}. Invite with /invite @bot in Slack."
            ) from exc
        raise RuntimeError(f"slack_channel_digest: {err}") from exc

    if reaction:
        matched = [m for m in messages if isinstance(m, dict) and reaction in _reaction_names(m)]
    else:
        matched = [m for m in messages if isinstance(m, dict)]

    candidates: list[dict[str, Any]] = []
    for msg in matched:
        ts = str(msg.get("ts", "") or "")
        thread_ts = str(msg.get("thread_ts", "") or "")
        if thread_ts and thread_ts != ts:
            # A reacted thread reply (broadcast to the channel), not a parent — it has no "main
            # comment" of its own to anchor a digest item, so it's out of scope rather than
            # mis-rendered as a standalone problem with no answer.
            continue
        candidates.append(msg)
    if max_messages is not None:
        candidates = candidates[:max_messages]

    items: list[dict[str, Any]] = []
    for msg in candidates:
        thread_ts = str(msg.get("thread_ts", "") or "")
        replies: list[dict[str, str]] = []
        if thread_ts and int(msg.get("reply_count", 0) or 0) > 0:
            try:
                thread_resp = client.conversations_replies(channel=channel_id, ts=thread_ts, limit=_THREAD_REPLY_LIMIT)
            except SlackApiError as exc:
                # Deliberately NOT re-raising here (unlike the whole-fetch failures
                # above and in fetch_slack_thread): this is one reply-fetch
                # among possibly dozens of digest items, all already successfully
                # scanned from history. Aborting the entire digest over one flaky
                # thread would throw away every other item's real content. The
                # failure is scoped to just this item's replies, clearly attributed
                # to "system" (not a participant), and unambiguously marked as a
                # failure rather than phrased as if it were an answer — so an agent
                # summarizing the digest can't mistake it for real conversation
                # content the way the whole-payload fetch failures could.
                err = format_slack_error(exc, context=f"conversations.replies({channel_id})")
                replies = [{"author": "system", "text": f"(failed to fetch replies: {err})"}]
            else:
                thread_msgs = thread_resp.get("messages", [])
                if isinstance(thread_msgs, list):
                    for reply in thread_msgs[1:]:  # index 0 is the parent itself
                        if not isinstance(reply, dict):
                            continue
                        text = extract_message_text(reply)
                        if text:
                            replies.append({"author": message_author(reply), "text": text})
        items.append(
            {
                "author": message_author(msg),
                "problem": extract_message_text(msg),
                "replies": replies,
            }
        )

    return _render_digest(items, truncated=truncated, reaction=reaction)
