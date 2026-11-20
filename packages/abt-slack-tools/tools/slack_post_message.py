"""``slack_post_message`` tool."""

from __future__ import annotations

from abt.integrations.slack.post import post_slack_message
from langchain_core.tools import tool

from ._common import run


@tool(parse_docstring=True)
def slack_post_message(channel: str, text: str, thread_ts: str = "") -> str:
    """Post a message to a Slack channel or reply in a thread, as the bot. This writes to Slack and cannot be undone by you.

    Only post when the task asks for it, and read the channel first if you are unsure it is the right place.
    The bot must be a member of the channel. Write Slack mrkdwn: *bold*, _italic_, `code`, <https://example.com|link text>
    and <@USERID> to mention one person. Messages containing <!channel>, <!here> or <!everyone> are
    rejected. The result gives the message's ts; use it as thread_ts to continue that thread.

    Args:
        channel: Conversation id (C... public, G... private), or a message permalink to post into that message's channel.
        text: Message body in mrkdwn, at most 40,000 characters; keep it short enough to read in Slack.
        thread_ts: Timestamp of the thread's first message to reply in that thread. Slack posts an unknown timestamp as an ordinary message, so copy it from a hit. Leave empty to start a new top-level message.
    """
    return run(lambda: post_slack_message(channel=channel, text=text, thread_ts=thread_ts or None))
