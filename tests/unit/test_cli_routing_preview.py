"""Unit tests for :mod:`abt.cli._routing_preview`."""

from __future__ import annotations

import io

import pytest

from abt.cli._routing_preview import _routing_kind_badge, emit_routing_preview
from abt.commands.routing import RoutingDecision, RoutingStrategy


def test_routing_kind_badge_plain_agent() -> None:
    assert _routing_kind_badge("Agent", uc=False) == "[Agent]"


def test_routing_kind_badge_styled_agent() -> None:
    s = _routing_kind_badge("Agent", uc=True)
    assert "Agent" in s


def test_emit_routing_preview_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    buf = io.StringIO()
    monkeypatch.setattr("abt.cli._routing_preview.sys.stderr", buf)
    decision = RoutingDecision(
        strategy=RoutingStrategy.AGENT_DELEGATED,
        name="leaf",
        reason="picked",
    )
    emit_routing_preview("do it", decision)
    out = buf.getvalue()
    assert 'Routing: "do it"' in out
    assert "leaf" in out
    assert "[Agent]" in out
    assert "picked" in out


def test_emit_routing_preview_with_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    buf = io.StringIO()
    buf.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr("abt.cli._routing_preview.sys.stderr", buf)
    decision = RoutingDecision(
        strategy=RoutingStrategy.AGENT_ISOLATED,
        name="my-agent",
        reason="agent wins",
    )
    emit_routing_preview("run something", decision)
    out = buf.getvalue()
    assert "my-agent" in out
    assert "agent wins" in out
