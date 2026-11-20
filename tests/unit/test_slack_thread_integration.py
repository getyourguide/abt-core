"""Tests for ``abt.integrations.slack.thread``."""

from __future__ import annotations

from abt.integrations.slack.thread import (
    extract_message_text,
    render_thread_markdown,
)


def test_extract_message_text_attachment_only() -> None:
    msg = {
        "bot_id": "BDATADOG",
        "text": "",
        "attachments": [{"fallback": "Datadog alert", "text": "CPU high on host-1"}],
    }
    assert "Datadog alert" in extract_message_text(msg)


def test_extract_message_text_rich_text_link() -> None:
    msg = {
        "user": "U1",
        "blocks": [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [{"type": "link", "text": "runbook", "url": "https://x"}],
                    }
                ],
            }
        ],
    }
    assert "runbook" in extract_message_text(msg)


def test_render_thread_markdown_skips_empty() -> None:
    out = render_thread_markdown(
        [
            {"user": "U1", "text": "hello"},
            {"user": "U2", "text": ""},
            {"bot_id": "B1", "text": "bot says"},
        ]
    )
    assert "[U1] hello" in out
    assert "[bot:B1] bot says" in out
    assert "U2" not in out
