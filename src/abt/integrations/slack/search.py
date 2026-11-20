"""Slack message search.

A bot token cannot call ``search.messages`` (Slack allows it for user tokens only), so with a bot token the
search is a keyword scan over ``conversations.history`` of the channels the caller names. A configured user
token (``user_token``) switches to Slack's real workspace search when no channels are named.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from abt.exceptions import DOCS_BASE_URL
from abt.integrations._credentials import resolve_credentials
from abt.integrations.slack.client import (
    format_slack_error,
    optional_user_token,
    require_bot_token,
    resolve_user_names,
    slack_client,
    slack_error_code,
)
from abt.integrations.slack.refs import format_ts, parse_window, resolve_conversation_id, ts_date
from abt.integrations.slack.thread import extract_message_text, message_author

MAX_SEARCH_LIMIT = 25
MAX_HISTORY_CHANNELS = 3
_PAGE_SIZE = 200
# Pages per channel: bounds the calls one search makes against a tier-limited endpoint.
_MAX_PAGES = 5
_EXCERPT_CHARS = 800

_MATCH_MODES = frozenset({"phrase", "token"})


def _split_csv(raw: str | None) -> list[str]:
    return [p.strip() for p in (raw or "").split(",") if p.strip()]


def normalize_slack_match_mode(match_mode: str) -> str:
    """Return ``phrase`` or ``token``."""
    mode = (match_mode or "phrase").strip().lower()
    if mode not in _MATCH_MODES:
        raise ValueError(f"match_mode must be one of {sorted(_MATCH_MODES)}, got {match_mode!r}")
    return mode


def resolve_slack_search_match(query: str, *, match_mode: str = "phrase") -> tuple[str, str | list[str]]:
    """Build matcher payload from *query* and *match_mode*.

    * ``phrase`` — case-insensitive substring match for the full query string.
    * ``token`` — split *query* on whitespace; every token must appear somewhere in the message.
    """
    raw = query.strip()
    mode = normalize_slack_match_mode(match_mode)
    if mode == "token":
        tokens = raw.split()
        if not tokens:
            raise ValueError("query must contain at least one token when match_mode='token'")
        return ("token", tokens)
    return ("phrase", raw)


def message_matches_slack_query(text: str, *, mode: str, payload: str | list[str]) -> bool:
    """Return whether *text* satisfies a parsed slack search query."""
    haystack = text.lower()
    if mode == "token":
        if not isinstance(payload, list):
            raise TypeError(f"token mode requires list payload, got {type(payload).__name__}")
        return all(token.lower() in haystack for token in payload)
    if not isinstance(payload, str):
        raise TypeError(f"phrase mode requires str payload, got {type(payload).__name__}")
    return payload.lower() in haystack


def _permalink_from_message(channel_id: str, ts: str, permalink: str | None) -> str:
    if permalink:
        return permalink.strip()
    if not channel_id or not ts:
        return ""
    compact = ts.replace(".", "")
    return f"https://slack.com/archives/{channel_id}/p{compact}"


def format_slack_search_results(
    hits: list[dict[str, Any]],
    *,
    total: int | None = None,
    truncated_note: str | None = None,
) -> str:
    """Format search hits as markdown."""
    if not hits:
        return "(no Slack messages found)"
    lines: list[str] = []
    if truncated_note:
        lines.append(truncated_note)
    for item in hits:
        channel_name = str(item.get("channel_name", "") or "").strip()
        channel_id = str(item.get("channel_id", "") or "").strip()
        msg_ts = str(item.get("message_ts", "") or item.get("ts", "") or "").strip()
        header = f"## #{channel_name}" if channel_name else "## Slack message"
        if msg_ts:
            header += f" · {format_ts(msg_ts)}"
        permalink = _permalink_from_message(
            channel_id,
            str(item.get("message_ts", "") or item.get("ts", "") or ""),
            str(item.get("permalink", "") or "") or None,
        )
        if permalink:
            header += f"\n{permalink}"
        author = str(item.get("author_name", "") or "").strip()
        author_id = str(item.get("author_user_id", "") or "").strip()
        if author:
            header += f"\n{author}"
        elif author_id:
            header += f"\n{author_id}"
        thread_ts = str(item.get("thread_ts", "") or msg_ts).strip()
        if channel_id and thread_ts:
            header += f"\nchannel_id={channel_id} · thread_ts={thread_ts}"
        content = str(item.get("content", "") or item.get("text", "") or "").strip()
        excerpt = content[:_EXCERPT_CHARS]
        if len(content) > len(excerpt):
            excerpt += f" … [{len(content) - len(excerpt)} more characters; slack_thread_view has the full message]"
        lines.append(header + (f"\n{excerpt}" if excerpt else ""))
    out = "\n\n".join(lines)
    if total is not None and len(hits) < total:
        out += f"\n\n(showing {len(hits)}/{total} hits)"
    return out


def _hit_from_message(
    msg: dict[str, Any], *, channel_id: str, mode: str, payload: str | list[str]
) -> dict[str, Any] | None:
    # Alert and bot posts often carry their content in attachments or blocks and leave ``text`` empty.
    text = extract_message_text(msg)
    if not message_matches_slack_query(text, mode=mode, payload=payload):
        return None
    ts = str(msg.get("ts", "") or "").strip()
    return {
        "channel_id": channel_id,
        "channel_name": channel_id,
        "author_user_id": str(msg.get("user", "") or "").strip() or message_author(msg),
        "message_ts": ts,
        "thread_ts": str(msg.get("thread_ts", "") or ts).strip(),
        "content": text,
        "permalink": _permalink_from_message(channel_id, ts, None),
    }


@dataclass
class _ChannelScan:
    channel_id: str
    hits: list[dict[str, Any]] = field(default_factory=list)
    scanned: int = 0
    oldest_seen: str = ""
    more_history: bool = False
    problem: str = ""
    rate_limited: bool = False


def _history_page(client: Any, channel_id: str, cursor: str, oldest: str | None, latest: str | None) -> dict[str, Any]:
    # Bounds and cursor are sent only when set, so the call stays the plain one for the common case.
    optional = {"oldest": oldest, "latest": latest, "cursor": cursor or None}
    extra = {k: v for k, v in optional.items() if v is not None}
    return client.conversations_history(channel=channel_id, limit=_PAGE_SIZE, **extra)


def _scan_channel(
    client: Any,
    channel_id: str,
    *,
    mode: str,
    payload: str | list[str],
    want: int,
    oldest: str | None,
    latest: str | None,
) -> _ChannelScan:
    scan = _ChannelScan(channel_id)
    cursor = ""
    for _ in range(_MAX_PAGES):
        try:
            response = _history_page(client, channel_id, cursor, oldest, latest)
        except Exception as exc:
            scan.problem = format_slack_error(exc, context=f"conversations.history({channel_id})")
            # A rate limit applies to the whole token; the caller stops scanning other channels too.
            scan.rate_limited = slack_error_code(exc) == "ratelimited"
            scan.more_history = scan.more_history or scan.rate_limited
            return scan
        messages = [m for m in response.get("messages") or [] if isinstance(m, dict)]
        scan.scanned += len(messages)
        if messages:
            scan.oldest_seen = str(messages[-1].get("ts", "") or scan.oldest_seen)
        for msg in messages:
            hit = _hit_from_message(msg, channel_id=channel_id, mode=mode, payload=payload)
            if hit:
                scan.hits.append(hit)
        metadata = response.get("response_metadata") or {}
        cursor = str(metadata.get("next_cursor", "") or "") if isinstance(metadata, dict) else ""
        scan.more_history = bool(response.get("has_more")) and bool(cursor)
        if len(scan.hits) >= want or not scan.more_history:
            return scan
    return scan


def _coverage(scans: list[_ChannelScan], *, after: str | None) -> str:
    """What was and was not read, so that "no hits" is not mistaken for "never said"."""
    lines = [
        "[Coverage] keyword scan of channel history (top-level messages only: replies inside threads are not "
        "searched; open a thread with slack_thread_view)."
    ]
    for scan in scans:
        if scan.problem:
            lines.append(f"- {scan.channel_id}: not fully scanned: {scan.problem}")
            continue
        reach = f"back to {ts_date(scan.oldest_seen)}" if scan.oldest_seen else "no messages"
        tail = ""
        if scan.more_history:
            tail = "; older messages exist, narrow the window with after/before to read them"
        elif after:
            tail = f"; window from {after} fully read"
        else:
            tail = "; start of channel history reached"
        lines.append(f"- {scan.channel_id}: {scan.scanned} message(s) scanned, {reach}{tail}")
    return "\n".join(lines)


def _scan_channels(
    client: Any,
    channel_ids: list[str],
    *,
    mode: str,
    payload: str | list[str],
    limit: int,
    oldest: str | None,
    latest: str | None,
) -> list[_ChannelScan]:
    scans: list[_ChannelScan] = []
    for channel_id in channel_ids:
        scan = _scan_channel(client, channel_id, mode=mode, payload=payload, want=limit, oldest=oldest, latest=latest)
        scans.append(scan)
        if scan.rate_limited:
            break
    # Channels never reached are listed too: their absence from the hits must not read as "no match".
    scans += [
        _ChannelScan(skipped, problem="not scanned: stopped after Slack rate limited an earlier channel")
        for skipped in channel_ids[len(scans) :]
    ]
    return scans


def _search_via_history(
    client: Any,
    *,
    query: str,
    channel_ids: list[str],
    limit: int,
    match_mode: str,
    after: str | None,
    before: str | None,
) -> str:
    mode, payload = resolve_slack_search_match(query, match_mode=match_mode)
    oldest, latest = parse_window(after, before)
    scans = _scan_channels(
        client,
        channel_ids,
        mode=mode,
        payload=payload,
        limit=limit,
        oldest=oldest,
        latest=latest,
    )
    if all(scan.problem and not scan.hits for scan in scans):
        raise RuntimeError("slack_search: " + "; ".join(scan.problem for scan in scans))

    hits = sorted((h for scan in scans for h in scan.hits), key=lambda h: float(h["message_ts"] or 0), reverse=True)
    hits = hits[:limit]
    names = resolve_user_names(
        client, [h["author_user_id"] for h in hits if not h["author_user_id"].startswith("bot:")]
    )
    for hit in hits:
        hit["author_name"] = names.get(hit["author_user_id"], "")
    body = format_slack_search_results(hits) if hits else "(no matching messages)"
    return f"{body}\n\n{_coverage(scans, after=after)}"


def _day_operators(oldest: str | None, latest: str | None) -> str:
    """``after:``/``before:`` for search.messages, which takes whole days and excludes the day it names.

    The query is widened to whole days (``after`` names the day before the bound's own, ``before`` the day after it
    unless the bound is exactly midnight); the caller trims the hits back to the exact bounds.
    """
    out = ""
    if oldest:
        out += f" after:{ts_date(float(oldest) - 86_400)}"
    if latest:
        end = float(latest) if float(latest) % 86_400 == 0 else float(latest) + 86_400
        out += f" before:{ts_date(end)}"
    return out


def _in_window(ts: object, oldest: str | None, latest: str | None) -> bool:
    try:
        moment = float(str(ts))
    except ValueError:
        return True
    return (oldest is None or moment >= float(oldest)) and (latest is None or moment < float(latest))


def _search_via_api(user_token: str, *, query: str, limit: int, after: str | None, before: str | None) -> str:
    """Workspace search through ``search.messages``, which only a user token may call."""
    oldest, latest = parse_window(after, before)
    operators = _day_operators(oldest, latest)
    try:
        response = slack_client(user_token).search_messages(
            query=query + operators, count=limit, sort="timestamp", sort_dir="desc"
        )
    except Exception as exc:
        raise RuntimeError("slack_search: " + format_slack_error(exc, context="search.messages")) from exc
    block = response.get("messages") or {}
    matches = [m for m in block.get("matches") or [] if isinstance(m, dict)]
    inside = [m for m in matches if _in_window(m.get("ts"), oldest, latest)]
    trimmed = len(inside) < len(matches)
    hits = []
    for match in inside:
        channel = match.get("channel") or {}
        hits.append(
            {
                "channel_id": str(channel.get("id", "")),
                "channel_name": str(channel.get("name", "")),
                "author_user_id": str(match.get("user", "")),
                "author_name": str(match.get("username", "")),
                "message_ts": str(match.get("ts", "")),
                "thread_ts": str(match.get("thread_ts") or match.get("ts") or ""),
                "content": str(match.get("text", "")),
                "permalink": str(match.get("permalink", "")),
            }
        )
    total = block.get("total")
    # Slack's total counts the widened whole-day window, so it no longer describes the trimmed hits.
    out = format_slack_search_results(hits, total=int(total) if isinstance(total, int) and not trimmed else None)
    return (
        out
        + "\n\n[Coverage] Slack workspace search as the token's user: only what that user can see; thread replies are included."
    )


def search_slack_messages(
    *,
    query: str,
    channels: str | None = None,
    limit: int = 10,
    match_mode: str = "phrase",
    after: str | None = None,
    before: str | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Search Slack and return markdown.

    With *channels* (conversation ids, at most ``MAX_HISTORY_CHANNELS``) it scans their recent top-level
    history with the bot token. Without channels it uses Slack's workspace search when the credentials hold a
    ``user_token``; Slack lets only user tokens call ``search.messages``. *after* / *before* are ISO-8601 bounds.
    """
    query = query.strip()
    if not query:
        raise ValueError("query must not be empty")
    match_mode = normalize_slack_match_mode(match_mode)
    if not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}, got {limit}.")

    # dict.fromkeys: a permalink and a bare id of one channel must not be scanned twice.
    channel_ids = list(dict.fromkeys(resolve_conversation_id(c, name="channels") for c in _split_csv(channels)))
    if len(channel_ids) > MAX_HISTORY_CHANNELS:
        raise ValueError(f"channels takes at most {MAX_HISTORY_CHANNELS} conversation ids, got {len(channel_ids)}.")
    # Parsed here so a bad or inverted window fails before any credential lookup or API call.
    parse_window(after, before)
    creds = resolve_credentials(credentials, "slack")
    if channel_ids:
        client = slack_client(require_bot_token(creds, context="slack_search"))
        return _search_via_history(
            client,
            query=query,
            channel_ids=channel_ids,
            limit=limit,
            match_mode=match_mode,
            after=after,
            before=before,
        )
    user_token = optional_user_token(creds)
    if not user_token:
        raise ValueError(
            'slack_search: pass channels="C…,G…" (conversation ids the bot is a member of), or add '
            "'user_token' to the slack credentials in profiles.yaml for workspace-wide search. "
            f"See {DOCS_BASE_URL}reference/slack-tools/."
        )
    return _search_via_api(user_token, query=query, limit=limit, after=after, before=before)
