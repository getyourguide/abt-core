"""Render :class:`abt.exceptions.AbtError` for stderr (shared by ``main()``)."""

from __future__ import annotations

import sys

from abt.cli._ui import error, hint, plain
from abt.exceptions import AbtError
from abt.infra.terminal_style import styled, use_color


def echo_abt_error(exc: AbtError) -> None:
    """Print message, optional hint, and optional error code."""
    error(str(exc))
    if exc.hint:
        hint(exc.hint)
    if exc.code:
        uc = use_color(sys.stderr)
        code_line = f"({exc.code})"
        plain(styled(code_line, dim=True, use_c=uc) if uc else code_line, err=True)
