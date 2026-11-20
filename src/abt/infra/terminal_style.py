"""TTY-aware styling for CLI and reporters (no dependency on ``abt.cli`` — avoids import cycles)."""

from __future__ import annotations

import os
import sys
from typing import IO, Any

import rich_click as click


def use_color(stream: IO[str] | None = None) -> bool:
    """Respect ``NO_COLOR``; treat *stream* as TTY (default: stdout)."""
    if os.environ.get("NO_COLOR", "").strip():
        return False
    s = stream if stream is not None else sys.stdout
    return bool(getattr(s, "isatty", lambda: False)())


def styled(text: str, *, use_c: bool, **kwargs: Any) -> str:
    return click.style(text, **kwargs) if use_c else text


def echo(text: str = "", *, err: bool = False) -> None:
    click.echo(text, err=err)


def echo_error(msg: str, *, use_c: bool | None = None) -> None:
    """Print ``ERROR: msg`` on stderr with optional styling."""
    uc = use_color(sys.stderr) if use_c is None else use_c
    label = styled("ERROR:", fg="red", bold=True, use_c=uc)
    click.echo(f"{label} {msg}", err=True)


__all__ = ["echo", "echo_error", "styled", "use_color"]
