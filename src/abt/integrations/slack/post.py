"""Slack message posting — single choke point for agent tools."""

from __future__ import annotations

import re
from typing import Any

from abt.integrations._credentials import resolve_credentials
from abt.integrations._resilience import IntegrationError
from abt.integrations.slack.client import format_slack_error, require_bot_token, slack_client
from abt.integrations.slack.refs import resolve_conversation_id, resolve_thread_ts

# Slack truncates longer text; refusing is better than posting half of an answer.
MAX_MESSAGE_CHARS = 40_000
# <!channel>, <!here>, <!everyone> notify every member: an agent must not do that on its own.
_BROADCAST = re.compile(r"<!(channel|here|everyone)(?:\|[^>]*)?>")


def post_slack_message(
    *,
    channel: str,
    text: str,
    thread_ts: str | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Post a message to a Slack channel or thread."""
    channel_id = resolve_conversation_id(channel, name="channel")
    message = text.strip()
    if not message:
        raise ValueError("text must not be empty.")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ValueError(f"text is {len(message)} characters; Slack accepts at most {MAX_MESSAGE_CHARS}. Split it.")
    if mention := _BROADCAST.search(message):
        raise ValueError(
            f"text contains the broadcast mention {mention.group(0)}, which notifies the whole channel. "
            "Remove it; mention individual people with <@USERID> instead."
        )

    creds = resolve_credentials(credentials, "slack")
    token = require_bot_token(creds, context="slack_post_message")
    client = slack_client(token)
    kwargs: dict[str, Any] = {"channel": channel_id, "text": message}
    if thread_ts and thread_ts.strip():
        kwargs["thread_ts"] = resolve_thread_ts(thread_ts)
    try:
        resp = client.chat_postMessage(**kwargs)
    except Exception as exc:
        raise IntegrationError(format_slack_error(exc, context="slack_post_message"), retryable=False) from exc

    # slack_sdk's SlackResponse is a mapping but not a dict subclass.
    ts = resp.get("ts") if hasattr(resp, "get") else getattr(resp, "ts", None)
    if "thread_ts" in kwargs:
        return f"Reply posted to {channel_id} in thread {kwargs['thread_ts']}" + (f" (ts={ts})." if ts else ".")
    if ts:
        # The ts of a top-level post is the thread_ts a follow-up reply needs.
        return f"Message posted to {channel_id} (ts={ts}). Reply in its thread with thread_ts={ts}."
    return f"Message posted to {channel_id}."
