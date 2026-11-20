"""Tests for :mod:`abt.infra.terminal_style`."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.infra.terminal_style import echo, styled, use_color


def test_use_color_respects_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    assert use_color() is False


def test_use_color_true_when_stream_is_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = MagicMock()
    stream.isatty.return_value = True
    assert use_color(stream) is True


def test_use_color_false_when_stream_not_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = MagicMock()
    stream.isatty.return_value = False
    assert use_color(stream) is False


def test_styled_without_color_returns_plain() -> None:
    assert styled("hi", use_c=False, bold=True) == "hi"


def test_styled_with_color_delegates_to_click_style() -> None:
    with patch("abt.infra.terminal_style.click.style", return_value="STYLED") as cs:
        assert styled("hi", use_c=True, bold=True) == "STYLED"
    cs.assert_called_once_with("hi", bold=True)


def test_echo_delegates_to_click_echo() -> None:
    with patch("abt.infra.terminal_style.click.echo") as ce:
        echo("x", err=True)
    ce.assert_called_once_with("x", err=True)
