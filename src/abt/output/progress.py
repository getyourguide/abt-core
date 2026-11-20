"""Shared Rich spinner-table renderer — single choke point for live per-unit progress.

This primitive is the *only* place where `rich.Progress` is configured for the
CLI. Both :class:`~abt.output.sink.RichProgressSink` (per-agent rows during
``abt run`` / ``dispatch``) and :mod:`abt.testing.runner`
(per-case rows during ``abt test``) delegate rendering to a
:class:`SpanProgressView` so any future UX tweak (column layout, spinner
glyph, failure wording) lands in one file.

Semantics are the canonical :class:`RichProgressSink._progress` shape:

- ``SpinnerColumn(finished_text="✓")`` + description column + dim right
  column, rendered on stderr.
- ``begin(key, label)`` starts a row with ``right="running…"``.
- ``end(key, right=...)`` marks the row complete (``completed=total=1.0``);
  the caller builds the right-column text.
- ``stop(close_open_as=...)`` tears down the :class:`rich.Progress` and
  optionally closes any dangling rows as ``failed ({close_open_as})`` —
  exactly how ``RichProgressSink.stop_stream`` flushes ``interrupted`` spans
  today.

Gating is centralized in :func:`create_span_progress_view`, which returns
``None`` when rendering should be silent (non-TTY stderr, ``NO_COLOR``,
or any of ``--quiet`` / ``--no-progress`` / ``--debug`` / ``--final-response``). Callers treat ``None`` as the no-op
case — no dedicated null class needed.
"""

from __future__ import annotations

import os
import sys
import time

from rich.console import Console
from rich.progress import Progress, ProgressColumn, SpinnerColumn, Task, TaskID, TextColumn
from rich.text import Text

from abt.infra.token_usage_format import tokens_in_out_phrase


def stderr_tty_for_rich_progress() -> bool:
    """True when Rich progress should render on stderr (TTY, no ``NO_COLOR``)."""
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stderr.isatty()


def _format_elapsed(seconds: float) -> str:
    """Human-readable elapsed time: ``"120ms"`` / ``"3s"`` / ``"12.4s"``."""
    if seconds < 0.95:
        return f"{max(0.0, seconds) * 1000:.0f}ms"
    if abs(seconds - round(seconds)) < 0.05:
        return f"{round(seconds):.0f}s"
    return f"{seconds:.1f}s"


def _span_token_suffix(input_tokens: int, output_tokens: int) -> str:
    """``"  ·  1.2k in / 450 out"`` suffix when either count is positive; else empty."""
    if input_tokens <= 0 and output_tokens <= 0:
        return ""
    return f"  ·  {tokens_in_out_phrase(input_tokens, output_tokens)}"


_RUNNING = "running…"
# Short units finish before a counter adds information; it only helps once a unit feels slow.
_ELAPSED_AFTER_S = 3.0


class _StatusColumn(SpinnerColumn):
    """Spinner that settles on ``✓``, or a red ``✗`` for a row whose outcome text says it failed."""

    def render(self, task: Task) -> Text:
        if task.finished and str(task.fields.get("right", "")).startswith("failed"):
            return Text("✗", style="red")
        return super().render(task)


class _RightColumn(ProgressColumn):
    """Right-aligned status text; an in-flight ``running…`` row also shows how long it has been running."""

    def render(self, task: Task) -> Text:
        right = str(task.fields["right"])
        elapsed = task.elapsed
        if right == _RUNNING and not task.finished and elapsed is not None and elapsed >= _ELAPSED_AFTER_S:
            whole = int(elapsed)
            right = f"{_RUNNING} {whole}s" if whole < 60 else f"{_RUNNING} {whole // 60}m {whole % 60:02d}s"
        # Callers (bench) pass Rich markup such as a coloured bar, as the TextColumn this replaces rendered it.
        return Text.from_markup(right, style="dim", justify="right")


class SpanProgressView:
    """Rich spinner-table renderer for long-running, possibly-parallel units.

    One :class:`rich.Progress` per view. Not thread-safe in the raw sense,
    but safe for concurrent ``asyncio`` callers because Rich serializes
    updates internally. ``begin`` / ``end`` are keyed by string; calling
    ``end`` before ``begin`` — or twice — is a silent no-op.
    """

    def __init__(self, *, console: Console | None = None) -> None:
        self._console = console or Console(stderr=True, highlight=False, soft_wrap=True)
        self._progress: Progress | None = None
        # key -> (TaskID, monotonic start)
        self._rows: dict[str, tuple[TaskID, float]] = {}

    def _ensure_progress(self) -> Progress:
        if self._progress is None:
            self._progress = Progress(
                _StatusColumn(finished_text="✓"),
                TextColumn("{task.description}"),
                _RightColumn(),
                console=self._console,
                transient=False,
            )
            self._progress.start()
        return self._progress

    def begin(self, key: str, label: str, *, right: str = _RUNNING) -> None:
        """Add a new row with a live spinner. Re-calling with the same key is a no-op."""
        if key in self._rows:
            return
        progress = self._ensure_progress()
        tid = progress.add_task(label, total=None, right=right)
        self._rows[key] = (tid, time.monotonic())

    def update_right(self, key: str, right: str) -> None:
        """Refresh just the right column of an in-flight row (e.g. live elapsed updates)."""
        entry = self._rows.get(key)
        if entry is None or self._progress is None:
            return
        tid, _ = entry
        self._progress.update(tid, right=right)

    def end(self, key: str, *, right: str) -> None:
        """Mark row *key* complete with the supplied right-column text."""
        entry = self._rows.pop(key, None)
        if entry is None or self._progress is None:
            return
        tid, _ = entry
        self._progress.update(tid, completed=1.0, total=1.0, right=right)

    def elapsed(self, key: str) -> float:
        """Monotonic seconds since ``begin(key)``; 0 if unknown."""
        entry = self._rows.get(key)
        if entry is None:
            return 0.0
        _, started = entry
        return max(0.0, time.monotonic() - started)

    def stop(self, *, close_open_as: str | None = None) -> None:
        """Tear down the Rich widget, optionally closing dangling rows as ``failed ({reason})``.

        ``close_open_as="interrupted"`` matches :class:`RichProgressSink.stop_stream`
        today, which renders any still-running spans as ``failed (interrupted)``
        on Ctrl-C / abnormal termination.
        """
        if close_open_as is not None:
            for key in list(self._rows.keys()):
                self.end(key, right=f"failed ({close_open_as})")
        if self._progress is not None:
            self._progress.stop()
            self._progress = None
        self._rows.clear()


def create_span_progress_view(
    *,
    quiet: bool = False,
    no_progress: bool = False,
    debug: bool = False,
    final_response: bool = False,
    console: Console | None = None,
) -> SpanProgressView | None:
    """Build a view, or ``None`` when rendering should be silent.

    Returns ``None`` when any of the following hold, so callers can treat
    ``None`` as the no-op case without an extra adapter class:

    - stderr is not a TTY, or ``NO_COLOR`` is set
    - the CLI asked for ``--quiet`` / ``--no-progress`` / ``--debug`` /
      ``--final-response``
    """
    if quiet or no_progress or debug or final_response:
        return None
    if not stderr_tty_for_rich_progress():
        return None
    return SpanProgressView(console=console)


__all__ = [
    "SpanProgressView",
    "create_span_progress_view",
    "stderr_tty_for_rich_progress",
]
