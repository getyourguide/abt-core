"""Slack thread fetch and markdown rendering (shared by source provider and tools)."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from abt.infra.http_redirect import urlopen_same_origin_headers
from abt.integrations._credentials import resolve_credentials
from abt.integrations._resilience import with_retry
from abt.integrations.slack.client import (
    format_slack_error,
    require_bot_token,
    resolve_user_names,
    slack_api_error_type,
    slack_client,
    slack_error_code,
)
from abt.integrations.slack.refs import format_ts, resolve_thread_target

if TYPE_CHECKING:
    from abt.infra.llm.image_support import ImageAttachment

_log = logging.getLogger(__name__)

#: A brand-new top-level message can be fetched via ``conversations.replies``
#: before Slack's own backend has finished indexing it — a real-time
#: ``message`` trigger (no human-driven delay, unlike mention/reaction
#: triggers) can race that window and see ``thread_not_found`` for a thread
#: that exists moments later. Retry a few times before giving up.
_THREAD_NOT_FOUND_RETRY_ATTEMPTS = 3
_THREAD_NOT_FOUND_RETRY_BASE_DELAY_SECONDS = 0.3


class SlackNotInChannelError(RuntimeError):
    """The bot is not a member of the channel, so Slack returns none of its threads until it is invited."""


def _is_transient_thread_not_found(exc: BaseException) -> bool:
    return slack_error_code(exc) == "thread_not_found"


def message_author(message: dict[str, Any]) -> str:
    user = str(message.get("user", "") or "").strip()
    if user:
        return user
    bot_id = str(message.get("bot_id", "") or "").strip()
    if bot_id:
        return f"bot:{bot_id}"
    return "unknown"


def _append_unique(parts: list[str], val: str) -> None:
    v = val.strip()
    # Slack repeats one message as ``text``, a block and an attachment fallback; a fragment already
    # contained in what was collected adds nothing.
    if v and not any(v in part for part in parts):
        parts.append(v)


def _walk_rich_text_elements(obj: dict[str, Any]) -> list[str]:
    """Collect plain strings from nested Block Kit rich_text structures."""
    out: list[str] = []
    t = str(obj.get("type", "") or "")
    if t in {"text", "link"}:
        s = str(obj.get("text", "") or "").strip()
        if s:
            out.append(s)
    for child in obj.get("elements") or []:
        if isinstance(child, dict):
            out.extend(_walk_rich_text_elements(child))
    return out


def _extract_text_from_blocks(blocks: list[Any]) -> list[str]:
    parts: list[str] = []
    for raw in blocks:
        if not isinstance(raw, dict):
            continue
        btype = str(raw.get("type", "") or "")
        if btype in ("section", "header"):
            txt = raw.get("text")
            if isinstance(txt, dict):
                _append_unique(parts, str(txt.get("text", "") or ""))
        elif btype == "context":
            for el in raw.get("elements") or []:
                if not isinstance(el, dict):
                    continue
                _append_unique(parts, str(el.get("text", "") or ""))
        elif btype == "rich_text":
            for fragment in _walk_rich_text_elements(raw):
                _append_unique(parts, fragment)
    return parts


def extract_message_text(msg: dict[str, Any]) -> str:
    """Flatten a Slack message dict (text, attachments, blocks) to plain text."""
    parts: list[str] = []
    _append_unique(parts, str(msg.get("text", "") or ""))
    for att in msg.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        for key in ("pretext", "text", "fallback"):
            _append_unique(parts, str(att.get(key, "") or ""))
        for field in att.get("fields") or []:
            if not isinstance(field, dict):
                continue
            title = str(field.get("title", "") or "").strip()
            value = str(field.get("value", "") or "").strip()
            if title or value:
                line = f"{title}: {value}" if title else value
                _append_unique(parts, line)

    block_list = msg.get("blocks")
    if isinstance(block_list, list):
        for fragment in _extract_text_from_blocks(block_list):
            _append_unique(parts, fragment)

    return "\n".join(parts)


def render_thread_markdown(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for msg in messages:
        text = extract_message_text(msg)
        if not text:
            continue
        lines.append(f"[{message_author(msg)}] {text}")
    return "\n".join(lines)


def _replies_page(
    client: Any, *, channel_id: str, thread_ts: str, limit: int, cursor: str | None = None
) -> tuple[list[dict[str, Any]], str]:
    """One ``conversations.replies`` page: ``(messages, next_cursor)``; the cursor is empty on the last page."""
    # A cursor is sent only when there is one: Slack rejects an empty value.
    extra = {"cursor": cursor} if cursor else {}
    try:
        response = with_retry(
            lambda: client.conversations_replies(channel=channel_id, ts=thread_ts, limit=limit, **extra),
            attempts=_THREAD_NOT_FOUND_RETRY_ATTEMPTS,
            base_delay_seconds=_THREAD_NOT_FOUND_RETRY_BASE_DELAY_SECONDS,
            retry_on=_is_transient_thread_not_found,
        )
    except slack_api_error_type() as exc:
        err = format_slack_error(exc, context=f"conversations.replies({channel_id})")
        if "not_in_channel" in err:
            raise SlackNotInChannelError(
                f"slack_thread: bot is not a member of {channel_id}. Invite with /invite @bot in Slack."
            ) from exc
        raise RuntimeError(f"slack_thread: {err}") from exc

    messages = response.get("messages", [])
    metadata = response.get("response_metadata") or {}
    next_cursor = str(metadata.get("next_cursor", "") or "") if isinstance(metadata, dict) else ""
    return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else [], next_cursor


def _fetch_thread_messages(
    *,
    channel_id: str,
    thread_ts: str,
    limit: int | str = 100,
    credentials: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch raw Slack thread messages (shared by text and image extraction)."""
    channel_id = channel_id.strip()
    thread_ts = thread_ts.strip()
    if not channel_id or not thread_ts:
        raise ValueError("channel_id and thread_ts are required")

    creds = resolve_credentials(credentials, "slack")
    token = require_bot_token(creds, context="slack_thread_view")
    try:
        parsed = int(limit)
    except (TypeError, ValueError):
        parsed = 100
    cap = max(1, min(parsed, 200))

    messages, _ = _replies_page(slack_client(token), channel_id=channel_id, thread_ts=thread_ts, limit=cap)
    return messages


_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")


def user_ids_in(messages: list[dict[str, Any]]) -> list[str]:
    """Authors and ``<@U…>`` mentions of *messages*, the ids whose names are worth looking up."""
    ids = [str(m.get("user", "") or "") for m in messages]
    ids += [mention for m in messages for mention in _MENTION.findall(extract_message_text(m))]
    return [i for i in ids if i]


def _author_label(message: dict[str, Any], names: dict[str, str]) -> str:
    user = str(message.get("user", "") or "").strip()
    if user:
        return f"{names[user]} ({user})" if user in names else user
    profile = message.get("bot_profile")
    bot_name = str(message.get("username") or (profile.get("name") if isinstance(profile, dict) else "") or "")
    if bot_name.strip():
        return f"{bot_name.strip()} (bot)"
    return message_author(message)


def render_thread_view(messages: list[dict[str, Any]], names: dict[str, str]) -> str:
    """Thread as one line per message: time, author, text; continuation lines indented, files named."""
    lines: list[str] = []
    for msg in messages:
        text = _MENTION.sub(lambda m: f"@{names.get(m.group(1), m.group(1))}", extract_message_text(msg))
        files = [str(f.get("name") or f.get("id") or "file") for f in msg.get("files") or [] if isinstance(f, dict)]
        if files:
            text = f"{text}\n[files: {', '.join(files)}]".strip()
        if not text:
            continue
        body = text.replace("\n", "\n  ")
        lines.append(f"[{format_ts(msg.get('ts'))}] {_author_label(msg, names)}: {body}")
    return "\n".join(lines)


def fetch_slack_thread_view(
    *,
    channel_id: str,
    thread_ts: str,
    limit: int = 100,
    cursor: str | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Thread read for the ``slack_thread_view`` tool.

    *channel_id* and *thread_ts* may be given as a message permalink. Authors and ``<@U…>`` mentions are
    shown by name when the token can read users. A thread longer than *limit* ends with the cursor that
    continues it.
    """
    channel, ts = resolve_thread_target(channel_id, thread_ts)
    creds = resolve_credentials(credentials, "slack")
    client = slack_client(require_bot_token(creds, context="slack_thread_view"))
    messages, next_cursor = _replies_page(client, channel_id=channel, thread_ts=ts, limit=limit, cursor=cursor)
    if cursor:
        # Slack repeats the thread's first message at the top of every page; the caller has it already.
        messages = [m for m in messages if str(m.get("ts", "")) != ts]

    names = resolve_user_names(client, user_ids_in(messages))
    body = render_thread_view(messages, names)
    if not body:
        return f"(thread {ts} in {channel} has no readable messages)"
    out = f"Thread {ts} in {channel}: {len(messages)} message(s) shown, oldest first.\n\n{body}"
    if next_cursor:
        out += f'\n\n[NOTE] More replies exist. Call again with cursor="{next_cursor}" to continue.'
    return out


def fetch_slack_thread(
    *,
    channel_id: str,
    thread_ts: str,
    limit: int | str = 100,
    credentials: dict[str, str] | None = None,
) -> str:
    """Fetch one Slack thread and return flattened markdown text."""
    messages = _fetch_thread_messages(channel_id=channel_id, thread_ts=thread_ts, limit=limit, credentials=credentials)
    return render_thread_markdown(messages)


def fetch_slack_thread_with_images(
    *,
    channel_id: str,
    thread_ts: str,
    bot_token: str,
    limit: int | str = 100,
    credentials: dict[str, str] | None = None,
) -> tuple[str, list[ImageAttachment]]:
    """Fetch thread text and download image attachments from the same API call.

    Returns ``(markdown_text, list[ImageAttachment])``.
    """
    messages = _fetch_thread_messages(channel_id=channel_id, thread_ts=thread_ts, limit=limit, credentials=credentials)
    text = render_thread_markdown(messages)
    files = extract_image_files(messages)
    images = download_slack_images(files, bot_token) if files else []
    return text, images


_DOWNLOAD_TIMEOUT = 30
_SLACK_FILE_HOST = "files.slack.com"


def _is_slack_file_url(url: str) -> bool:
    """Whether *url* is on Slack's file host: the only place the bot token may be sent.

    ``url_private`` comes from message payloads, which any workspace member can influence.
    """
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https" and (parts.hostname or "").lower() == _SLACK_FILE_HOST and parts.port in (None, 443)
        )
    except ValueError:
        # A malformed port or bracketed host: not a Slack URL, and one such attachment must not stop the others.
        return False


def extract_image_files(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract attachment (image or PDF) file metadata from Slack messages, oldest first.

    ``messages`` comes from ``conversations.replies``, oldest first. The thread-wide cap is
    ``MAX_IMAGES_PER_MESSAGE`` (the same limit ``_attach_images`` enforces on the final LLM
    message), so on a thread with more attachments than that, selection walks newest-to-oldest to
    keep the most recently posted ones — the ones a follow-up question is almost always about —
    instead of whichever attachments happened to land in the earliest messages. The kept subset
    is then reversed back to chronological order before returning.

    Filters on ``SUPPORTED_MEDIA_TYPES`` (images and PDF), so any mime type added there
    starts flowing through here with no other change.
    """
    from abt.infra.llm.image_support import MAX_IMAGE_BYTES, MAX_IMAGES_PER_MESSAGE, SUPPORTED_MEDIA_TYPES

    files: list[dict[str, Any]] = []
    for msg in reversed(messages):
        for f in msg.get("files") or []:
            if not isinstance(f, dict):
                continue
            mime = str(f.get("mimetype", "") or "")
            if mime not in SUPPORTED_MEDIA_TYPES:
                continue
            size = f.get("size")
            if isinstance(size, int) and size > MAX_IMAGE_BYTES:
                continue
            if f.get("url_private") or f.get("id"):
                files.append(f)
            if len(files) >= MAX_IMAGES_PER_MESSAGE:
                break
        if len(files) >= MAX_IMAGES_PER_MESSAGE:
            break
    files.reverse()
    return files


def download_slack_images(
    files: list[dict[str, Any]],
    bot_token: str,
) -> list[ImageAttachment]:
    """Download Slack attachments (images or PDFs) and return :class:`ImageAttachment` instances."""
    import urllib.request

    from abt.infra.llm.image_support import MAX_IMAGE_BYTES, ImageAttachment

    out: list[ImageAttachment] = []
    for f in files:
        url = f.get("url_private")
        if not url and f.get("id"):
            url = _resolve_url_via_files_info(f["id"], bot_token)
        if not url:
            continue
        if not _is_slack_file_url(url):
            _log.warning("Skipping Slack file %s: its URL is not on %s", f.get("name", "?"), _SLACK_FILE_HOST)
            continue
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {bot_token}"})  # noqa: S310
            with urlopen_same_origin_headers(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
                data = resp.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                _log.warning("Skipping oversized image %s", f.get("name", "?"))
                continue
            out.append(ImageAttachment(data=data, media_type=str(f["mimetype"]), name=f.get("name")))
        except Exception:
            _log.warning("Failed to download Slack image %s", f.get("name", "?"), exc_info=True)
    return out


def _resolve_url_via_files_info(file_id: str, bot_token: str) -> str | None:
    """Resolve ``url_private`` via Slack ``files.info`` (Socket Mode omits it)."""
    client = slack_client(require_bot_token({"bot_token": bot_token}, context="files.info"))
    try:
        response = with_retry(
            lambda: client.files_info(file=file_id),
            attempts=2,
            base_delay_seconds=0.5,
        )
        url = (response.get("file") or {}).get("url_private")
        return str(url) if url else None
    except Exception:
        _log.warning("files.info resolution failed for %s", file_id, exc_info=True)
    return None
