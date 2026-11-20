"""Tests for :mod:`abt.cli._abt_errors`."""

from __future__ import annotations

import io
import sys
from unittest.mock import patch

import pytest

from abt.cli._abt_errors import echo_abt_error
from abt.exceptions import AbtError


def test_echo_abt_error_prints_hint_and_code(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    exc = AbtError("bad", code="E_X", hint="fix it")
    echo_abt_error(exc)
    err = capsys.readouterr().err
    assert "ERROR: bad" in err
    assert "Hint: fix it" in err
    assert "(E_X)" in err


def test_echo_abt_error_with_color_uses_styled_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    buf = io.StringIO()
    buf.isatty = lambda: True  # type: ignore[method-assign]
    exc = AbtError("oops", code="E_Y")
    with patch.object(sys, "stderr", buf):
        echo_abt_error(exc)
    err = buf.getvalue()
    assert "oops" in err
    assert "E_Y" in err
