"""Unit tests for :class:`SlackExternalApproval.update_resolved`.

The resolution update (``chat.update`` after a decision has been made)
must preserve the audit-worthy content of the original approval-request
message: workflow, agent, tool, arguments, approval_id.  Collapsing to a
single banner loses that information from the thread and makes after-the-
fact investigation rely on the SQLite approvals store only.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from abt.adapters.slack.approvals import (
    SlackApprovalConfig,
    SlackApprovalOptions,
    SlackExternalApproval,
    _strip_instruction_blocks,
)
from abt.infra.approvals.models import ApprovalDecision


class _FakeSlackClient:
    """Records :py:meth:`chat_update` calls so we can assert on the payload."""

    def __init__(self) -> None:
        self.updated: list[dict[str, Any]] = []

    def chat_update(self, **kwargs: Any) -> dict[str, Any]:
        self.updated.append(kwargs)
        return {"ok": True, **kwargs}


@pytest.fixture(autouse=True)
def _patch_webclient(monkeypatch: pytest.MonkeyPatch) -> _FakeSlackClient:
    fake = _FakeSlackClient()
    monkeypatch.setattr("abt.adapters.slack.approvals._slack_webclient", lambda _token: fake)
    return fake


def _cfg() -> SlackApprovalConfig:
    return SlackApprovalConfig(bot_token=SecretStr("xoxb-test"), channel_id="C123")


def _opts() -> SlackApprovalOptions:
    return SlackApprovalOptions()


class TestSlackApprovalConfigIgnoresExtraCredentialFields:
    """``resource.py`` merges the *entire* ``credentials.slack`` profile
    namespace into this config. That namespace is shared with the Slack
    watch trigger, which also needs ``app_token`` (Socket Mode) — a field
    this REST-only adapter doesn't use. It must be ignored, not rejected."""

    def test_extra_app_token_field_is_ignored(self) -> None:
        cfg = SlackApprovalConfig.model_validate(
            {
                "bot_token": "xoxb-test",
                "app_token": "xapp-test",  # only used by the watch trigger, not approvals
                "channel_id": "C123",
            }
        )
        assert cfg.channel_id == "C123"
        assert not hasattr(cfg, "app_token")

    def test_missing_bot_token_still_rejected(self) -> None:
        with pytest.raises(Exception, match="bot_token"):
            SlackApprovalConfig.model_validate({"channel_id": "C123"})


def _original_blocks(tool: str = "delete_records") -> list[dict]:
    # Mirrors what SlackExternalApproval.post() persists in the handle.
    return [
        {"type": "header", "text": {"type": "plain_text", "text": "\U0001f510 Approval Required"}},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Workflow:* `wf_x`\n*Agent:* `agent_x`\n*Tool:* `{tool}`",
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": '*Arguments:*\n```{\n  "table": "users"\n}```',
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "React with :white_check_mark: to *approve* or :x: to *deny* this action.",
            },
        },
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "Approval ID: `ap_abc123`"}],
        },
    ]


@pytest.mark.asyncio
async def test_update_resolved_preserves_workflow_agent_tool_args(
    _patch_webclient: _FakeSlackClient,
) -> None:
    """Approved update keeps workflow / agent / tool / args / approval_id."""
    ea = SlackExternalApproval()
    handle = {
        "channel": "C123",
        "ts": "123.456",
        "text": "original plain text",
        "blocks": _original_blocks(),
    }
    await ea.update_resolved(
        handle,
        ApprovalDecision.approved,
        "U_ALICE",
        config=_cfg(),
        options=_opts(),
    )

    assert len(_patch_webclient.updated) == 1
    payload = _patch_webclient.updated[0]
    assert payload["channel"] == "C123"
    assert payload["ts"] == "123.456"
    blocks = payload["blocks"]

    flat = "\n".join((b.get("text") or {}).get("text", "") for b in blocks if b.get("type") == "section")
    # Audit info is preserved.
    assert "wf_x" in flat
    assert "agent_x" in flat
    assert "delete_records" in flat
    assert "users" in flat  # tool args
    # Resolution banner is present at the top.
    assert "Approved" in flat
    assert "<@U_ALICE>" in flat
    # Approval ID context block survives.
    ctx_blocks = [b for b in blocks if b.get("type") == "context"]
    ctx_text = " ".join(el.get("text", "") for b in ctx_blocks for el in b.get("elements", []))
    assert "ap_abc123" in ctx_text


@pytest.mark.asyncio
async def test_update_resolved_strips_reaction_instructions(
    _patch_webclient: _FakeSlackClient,
) -> None:
    """The "React with :emoji: to approve" line is noise after the decision —
    it should be stripped from the resolved message."""
    ea = SlackExternalApproval()
    handle = {
        "channel": "C123",
        "ts": "123.456",
        "text": "orig",
        "blocks": _original_blocks(),
    }
    await ea.update_resolved(
        handle,
        ApprovalDecision.denied,
        "U_BOB",
        config=_cfg(),
        options=_opts(),
    )

    payload = _patch_webclient.updated[0]
    flat = " ".join((b.get("text") or {}).get("text", "") for b in payload["blocks"] if b.get("type") == "section")
    assert "React with" not in flat
    assert "Denied" in flat


@pytest.mark.asyncio
async def test_update_resolved_falls_back_when_handle_lacks_blocks(
    _patch_webclient: _FakeSlackClient,
) -> None:
    """Older handles (channel + ts only) must still produce a clean single-line
    banner rather than crash."""
    ea = SlackExternalApproval()
    handle = {"channel": "C123", "ts": "123.456"}
    await ea.update_resolved(
        handle,
        ApprovalDecision.approved,
        "U_ALICE",
        config=_cfg(),
        options=_opts(),
    )

    payload = _patch_webclient.updated[0]
    assert len(payload["blocks"]) == 1
    text = payload["blocks"][0]["text"]["text"]
    assert "Approved" in text
    assert "<@U_ALICE>" in text


def test_strip_instruction_blocks_coalesces_adjacent_dividers() -> None:
    """Stripping a section between two dividers should not leave a doubled-up
    divider in the output."""
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": "x"}},
        {"type": "divider"},
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "React with :ok: to approve"},
        },
        {"type": "divider"},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "Approval ID"}],
        },
    ]
    cleaned = _strip_instruction_blocks(blocks)
    types = [b["type"] for b in cleaned]
    # Exactly one divider remains between header and context.
    assert types == ["header", "divider", "context"]
