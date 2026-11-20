"""Channel history read for the ``slack_channel_history`` tool: one page of top-level messages."""

from __future__ import annotations

from typing import Any

from abt.integrations._credentials import resolve_credentials
from abt.integrations.slack.client import (
    format_slack_error,
    require_bot_token,
    resolve_user_names,
    slack_api_error_type,
    slack_client,
)
from abt.integrations.slack.refs import format_ts, parse_window, resolve_conversation_id
from abt.integrations.slack.thread import render_thread_view, user_ids_in

# Slack allows 999, but a page of 100 messages is already more than a model reads well in one go.
MAX_HISTORY_LIMIT = 100


def _history_call(client: Any, **kwargs: Any) -> dict[str, Any]:
    context = f"conversations.history({kwargs['channel']})"
    try:
        return client.conversations_history(**kwargs)
    except slack_api_error_type() as exc:
        raise RuntimeError(f"slack_channel_history: {format_slack_error(exc, context=context)}") from exc


def _reply_note(message: dict[str, Any]) -> str:
    replies = int(message.get("reply_count", 0) or 0)
    if not replies:
        return ""
    return f"\n  [{replies} repl{'y' if replies == 1 else 'ies'} · thread_ts={message.get('thread_ts') or message.get('ts')}]"


def fetch_slack_channel_history(
    *,
    channel: str,
    limit: int = 30,
    after: str | None = None,
    before: str | None = None,
    cursor: str | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """The newest top-level messages of one conversation, shown oldest first.

    *after* / *before* are ISO-8601 bounds. Replies inside threads are not part of the channel history:
    each thread parent names its ``thread_ts`` so ``slack_thread_view`` can open it. A page that does not
    reach *after* ends with the cursor that continues into older messages.
    """
    channel_id = resolve_conversation_id(channel, name="channel")
    if not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_HISTORY_LIMIT}, got {limit}.")
    oldest, latest = parse_window(after, before)

    creds = resolve_credentials(credentials, "slack")
    client = slack_client(require_bot_token(creds, context="slack_channel_history"))
    # Optional arguments are sent only when set: Slack rejects an empty cursor and a zero bound changes meaning.
    optional = {"oldest": oldest, "latest": latest, "cursor": cursor or None}
    response = _history_call(
        client, channel=channel_id, limit=limit, **{k: v for k, v in optional.items() if v is not None}
    )

    raw = response.get("messages", [])
    messages = [m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
    if not messages:
        window = f" between {after or 'the start'} and {before or 'now'}" if (after or before) else ""
        return f"(no messages in {channel_id}{window})"

    names = resolve_user_names(client, user_ids_in(messages))

    lines = []
    for message in reversed(messages):
        rendered = render_thread_view([message], names)
        if rendered:
            lines.append(rendered + _reply_note(message))
    metadata = response.get("response_metadata") or {}
    next_cursor = str(metadata.get("next_cursor", "") or "") if isinstance(metadata, dict) else ""
    span = f"{format_ts(messages[-1].get('ts'))} to {format_ts(messages[0].get('ts'))}"
    out = f"{channel_id}: {len(messages)} message(s), {span}, oldest first.\n\n" + "\n".join(lines)
    if next_cursor:
        out += f'\n\n[NOTE] Older messages exist. Call again with cursor="{next_cursor}" to continue.'
    return out
