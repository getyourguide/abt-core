"""Unit tests for ``abt.infra.debug_log``."""

from __future__ import annotations

import logging

import pytest

from abt.infra.debug_log import (
    is_debug_log_enabled,
    log_debug_event,
)
from abt.infra.redaction import redact_sensitive_values


def test_redact_sensitive_values_nested_dict() -> None:
    raw = {
        "description": "hello",
        "nested": {"api_token": "secret123", "ok": 1},
        "Authorization": "Bearer x",
    }
    out = redact_sensitive_values(raw)
    assert out["description"] == "hello"
    assert out["nested"]["api_token"] == "***"
    assert out["nested"]["ok"] == 1
    assert out["Authorization"] == "***"


def test_log_debug_event_noop_when_level_info(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="abt.infra.debug_log"):
        log_debug_event("[TEST]", "ev", x=1)
    assert caplog.records == []


def test_is_debug_log_enabled_follows_logger_level(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        assert is_debug_log_enabled() is True
    with caplog.at_level(logging.INFO, logger="abt.infra.debug_log"):
        assert is_debug_log_enabled() is False
