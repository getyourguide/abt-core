"""Single UI facade for ``abt.cli`` and ``abt.commands``.

Why this module exists
----------------------
Calling ``click.echo`` / ``click.secho`` directly and hand-rolling color detection in each
CLI and command module causes two problems:

1. **Inconsistent output** — some commands styled errors, some didn't; some
   mixed ``click.echo(styled(...))`` with ``click.secho(...)`` inline.
2. **No single redaction seam** — secret redaction, JSON artifact emission and
   future telemetry all need one chokepoint. :func:`_emit` is it, and it routes
   strings through :func:`abt.infra.redaction.redact_sensitive_text` (C9).

Rules of the road
-----------------
- Use :func:`info` / :func:`warn` / :func:`error` / :func:`step` / :func:`header`
  for user-facing strings. Never call ``click.echo`` directly from ``cli/`` or
  ``commands/`` modules.
- Use :func:`plain` when the caller already built a styled string (dry-run
  renderers) or needs a raw line (JSON payloads).
- Styling is opt-out via ``NO_COLOR`` and auto-disabled for non-TTY streams;
  see :mod:`abt.infra.terminal_style`.
- Progress/phase announcements live in :class:`abt.cli._reporter.CliReporter`;
  this facade covers one-shot messages only.

Import discipline
-----------------
This module intentionally pulls only ``rich_click``,
:mod:`abt.infra.terminal_style` and :mod:`abt.infra.redaction`. It does *not*
import from ``abt.cli`` submodules (and nothing in ``abt.cli`` depends on it at
import time), so ``abt.commands.*`` can import from here without creating a
cycle.
"""

from __future__ import annotations

import sys
from typing import IO

import rich_click as click

from abt.infra.redaction import redact_sensitive_text
from abt.infra.terminal_style import styled, use_color

__all__ = [
    "error",
    "header",
    "hint",
    "info",
    "plain",
    "step",
    "warn",
]


def _emit(text: str, *, err: bool = False) -> None:
    """Single chokepoint for CLI output.

    Runs every line through :func:`redact_sensitive_text` so provider API keys,
    ``Bearer`` headers and PEM blocks that leak into error messages or dry-run
    plans are masked before hitting the terminal. Structured telemetry / JSON
    artifacts should call :func:`~abt.infra.redaction.redact_payload` upstream
    instead of relying on this scalar pass.
    """
    click.echo(redact_sensitive_text(text), err=err)


def _stream(err: bool) -> IO[str]:
    return sys.stderr if err else sys.stdout


def plain(text: str = "", *, err: bool = False) -> None:
    """Emit *text* unchanged (raw JSON, pre-styled dry-run plans, …)."""
    _emit(text, err=err)


def info(text: str, *, err: bool = False) -> None:
    """Emit an informational line with no decoration."""
    _emit(text, err=err)


def header(text: str, *, err: bool = False) -> None:
    """Emit a bold header line (plain on non-TTY / ``NO_COLOR``)."""
    uc = use_color(_stream(err))
    _emit(styled(text, bold=True, use_c=uc), err=err)


def step(text: str, *, err: bool = False) -> None:
    """Emit an indented step/bullet line."""
    uc = use_color(_stream(err))
    prefix = styled("  •", dim=True, use_c=uc) if uc else "  -"
    _emit(f"{prefix} {text}", err=err)


def warn(text: str) -> None:
    """Emit ``Warning: <text>`` on stderr (yellow when color enabled)."""
    uc = use_color(sys.stderr)
    label = styled("Warning:", fg="yellow", bold=True, use_c=uc)
    _emit(f"{label} {text}", err=True)


def error(text: str) -> None:
    """Emit ``ERROR: <text>`` on stderr (red when color enabled)."""
    uc = use_color(sys.stderr)
    label = styled("ERROR:", fg="red", bold=True, use_c=uc)
    _emit(f"{label} {text}", err=True)


def hint(text: str) -> None:
    """Emit ``Hint: <text>`` on stderr (yellow; matches AbtError rendering)."""
    uc = use_color(sys.stderr)
    label = styled("Hint:", fg="yellow", use_c=uc)
    _emit(f"{label} {text}", err=True)
