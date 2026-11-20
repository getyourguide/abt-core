from __future__ import annotations

import os
import sys
import types
import uuid
from pathlib import Path

import pytest
import yaml

from abt.adapters.slack import slack_dispatcher
from abt.core.orchestrator import RunResult


def _token_from_type_smoke_profile() -> str:
    profile_path = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project" / "profiles.yaml"
    data = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return ""
    profile = data.get("example", {})
    if not isinstance(profile, dict):
        return ""
    outputs = profile.get("outputs", {})
    if not isinstance(outputs, dict):
        return ""
    target_name = str(profile.get("target", "dev") or "dev")
    target = outputs.get(target_name, {})
    if not isinstance(target, dict):
        return ""
    credentials = target.get("credentials", {})
    if not isinstance(credentials, dict):
        return ""
    slack = credentials.get("slack", {})
    if not isinstance(slack, dict):
        return ""
    return str(slack.get("bot_token", "") or "").strip()


@pytest.mark.integration
def test_slack_dispatcher_stubbed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Committed-safe test: exercise dispatcher without real network calls."""
    captured: list[dict] = []
    module = types.ModuleType("slack_sdk")

    class _WebClient:
        def __init__(self, token: str) -> None:
            self.token = token

        def chat_postMessage(self, **kwargs):
            captured.append(kwargs)
            return {"ok": True}

    module.WebClient = _WebClient
    monkeypatch.setitem(sys.modules, "slack_sdk", module)

    slack_dispatcher(
        result=RunResult(ok=True, text="stubbed-dispatch"),
        config={"channel_id": "C0MOCK00002", "thread_ts": "1700000000.000002"},
        credentials={"bot_token": "xoxb-test"},
    )
    assert captured
    assert captured[0]["channel"] == "C0MOCK00002"
    assert captured[0]["thread_ts"] == "1700000000.000002"
    assert captured[0]["text"] == "stubbed-dispatch"


@pytest.mark.integration
@pytest.mark.external_live
def test_slack_dispatcher_live_opt_in() -> None:
    """One-off live Slack dispatch; only runs when explicitly enabled.

    Enable with:
      ABT_LIVE_SLACK_TEST=1 pytest -m "integration and external_live" \
        tests/integration/test_slack_dispatcher_integration.py::test_slack_dispatcher_live_opt_in
    """
    if os.environ.get("ABT_LIVE_SLACK_TEST") != "1":
        pytest.skip("Set ABT_LIVE_SLACK_TEST=1 to run live Slack dispatch")

    token = os.environ.get("ABT_SLACK_BOT_TOKEN", "").strip() or _token_from_type_smoke_profile()
    if not token:
        pytest.skip("No Slack bot token available")

    channel_id = os.environ.get("ABT_SLACK_CHANNEL_ID", "").strip()
    if not channel_id:
        pytest.skip("Set ABT_SLACK_CHANNEL_ID to a channel the bot can post to")
    thread_ts = os.environ.get("ABT_SLACK_THREAD_TS", "").strip()
    marker = f"abt-live-test-{uuid.uuid4().hex[:10]}"
    text = f"Live Slack dispatch integration test message ({marker}). Please ignore."

    slack_dispatcher(
        result=RunResult(ok=True, text=text),
        config={"channel_id": channel_id, "thread_ts": thread_ts},
        credentials={"bot_token": token},
    )
