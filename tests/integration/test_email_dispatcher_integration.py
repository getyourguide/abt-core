from __future__ import annotations

import os
import smtplib
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from abt.adapters.email import email_dispatcher
from abt.contracts.types import RunResult


def _email_creds_from_stress_profile() -> dict[str, str]:
    profile_path = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project" / "profiles.yaml"
    if not profile_path.exists():
        return {}
    data = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {}
    profile = data.get("example", {})
    if not isinstance(profile, dict):
        return {}
    outputs = profile.get("outputs", {})
    if not isinstance(outputs, dict):
        return {}
    target_name = str(profile.get("target", "dev") or "dev")
    target = outputs.get(target_name, {})
    if not isinstance(target, dict):
        return {}
    credentials = target.get("credentials", {})
    if not isinstance(credentials, dict):
        return {}
    email_creds = credentials.get("email", {})
    return email_creds if isinstance(email_creds, dict) else {}


@pytest.mark.integration
def test_email_dispatcher_stubbed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Committed-safe test: exercise dispatcher without real network calls."""
    captured: list[dict[str, Any]] = []

    class _FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
            self.host = host
            self.port = port

        def starttls(self, context: Any = None) -> None:
            pass

        def login(self, username: str, password: str) -> None:
            captured.append({"login": (username, password)})

        def send_message(self, msg, to_addrs: list[str]) -> None:
            captured.append({"to_addrs": to_addrs, "subject": msg["Subject"]})

        def __enter__(self) -> _FakeSMTP:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)

    email_dispatcher(
        result=RunResult(ok=True, text="stubbed-dispatch"),
        config={"to": "someone@example.com", "subject": "test"},
        credentials={"host": "smtp.example.com", "from_address": "bot@example.com"},
    )
    assert any("to_addrs" in c for c in captured)


@pytest.mark.integration
@pytest.mark.external_live
def test_email_dispatcher_live_opt_in() -> None:
    """One-off live email dispatch; only runs when explicitly enabled.

    Enable with:
      ABT_LIVE_EMAIL_TEST=1 pytest -m "integration and external_live" \
        tests/integration/test_email_dispatcher_integration.py::test_email_dispatcher_live_opt_in
    """
    if os.environ.get("ABT_LIVE_EMAIL_TEST") != "1":
        pytest.skip("Set ABT_LIVE_EMAIL_TEST=1 to run live email dispatch")

    creds = _email_creds_from_stress_profile()
    if not creds.get("host") or not creds.get("from_address"):
        pytest.skip("No email SMTP credentials available")

    to_address = os.environ.get("ABT_LIVE_EMAIL_TO", "").strip()
    if not to_address:
        pytest.skip("Set ABT_LIVE_EMAIL_TO to the recipient address for the live test")

    marker = f"abt-live-test-{uuid.uuid4().hex[:10]}"
    text = f"Live email dispatch integration test message ({marker}). Please ignore."

    email_dispatcher(
        result=RunResult(ok=True, text=text),
        config={"to": to_address, "subject": f"abt-core email exposure live test ({marker})"},
        credentials=creds,
    )
