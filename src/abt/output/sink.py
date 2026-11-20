"""Concrete sink implementations for live agent output during streaming.

The :class:`~abt.contracts.sinks.RunOutputSink` protocol lives in
:mod:`abt.contracts.sinks`.  This module contains only the concrete
implementations and the factory function.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from abt.contracts.bench import NodeObserver, current_node_observer
from abt.contracts.confirmation import ConfirmationRequest
from abt.contracts.sinks import RunOutputSink
from abt.log import get_logger
from abt.output.progress import (
    SpanProgressView,
    _format_elapsed,
    _span_token_suffix,
    stderr_tty_for_rich_progress,
)

_sink_log = get_logger(__name__)


def _span_label(name: str, index: int, total: int) -> str:
    return f"[{index}/{total}] {name}" if total > 1 else name


def _span_outcome(*, ok: bool, elapsed_s: float, input_tokens: int, output_tokens: int, error: str) -> str:
    """Right-hand text of a finished span, shared by the Rich rows and the plain-text lines."""
    tok = _span_token_suffix(input_tokens, output_tokens)
    if ok:
        return f"done in {_format_elapsed(elapsed_s)}{tok}"
    raw_err = (error or "").strip()
    if raw_err:
        disp = raw_err[:61] + "…" if len(raw_err) > 64 else raw_err
        return f"failed ({disp}){tok}"
    return f"failed{tok}"


class _StreamingWordBuffer:
    """Hold stdout chunks until a newline or trailing whitespace so the terminal wraps whole words."""

    def __init__(self, *, max_without_boundary: int = 220) -> None:
        self._buf = ""
        self._max = max_without_boundary

    def write(self, text: str) -> None:
        if not text:
            return
        self._buf += text
        self._emit_ready()

    def _emit_ready(self) -> None:
        while self._buf:
            if "\n" in self._buf:
                i = self._buf.index("\n")
                chunk = self._buf[: i + 1]
                self._buf = self._buf[i + 1 :]
                sys.stdout.write(chunk)
                sys.stdout.flush()
                continue
            if self._buf[-1].isspace():
                sys.stdout.write(self._buf)
                sys.stdout.flush()
                self._buf = ""
                break
            if len(self._buf) >= self._max:
                sys.stdout.write(self._buf)
                sys.stdout.flush()
                self._buf = ""
                break
            break

    def flush(self) -> None:
        if self._buf:
            sys.stdout.write(self._buf)
            sys.stdout.flush()
            self._buf = ""


class NullRunOutputSink:
    """Headless / no live transport."""

    def append_supervisor_token(self, text: str) -> None:
        pass

    def append_progress_markdown(self, text: str) -> None:
        pass

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        pass

    def tick(self) -> None:
        pass

    def stop_stream(self, markdown_text: str | None = None) -> None:
        pass

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        del name, index, total

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        del name, elapsed_s, input_tokens, output_tokens, ok, error

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        del req

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        del request_id, approved


class ConsoleOutputSink:
    """Simple terminal sink for local/CLI runs."""

    def __init__(self, *, stream_llm_output: bool = True, stream_progress: bool = True) -> None:
        self._stream_llm_output = stream_llm_output
        self._stream_progress = stream_progress
        self._stdout_buf = _StreamingWordBuffer() if stream_llm_output else None
        # name -> (label, start); the end call only carries the name.
        self._spans: dict[str, tuple[str, float]] = {}

    def append_supervisor_token(self, text: str) -> None:
        if not self._stream_llm_output:
            return
        if self._stdout_buf is not None:
            self._stdout_buf.write(text)
        else:
            print(text, end="", flush=True)

    def append_progress_markdown(self, text: str) -> None:
        if self._stream_progress:
            sys.stderr.write(text)
            sys.stderr.flush()

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        del kwargs
        if not self._stream_llm_output:
            return
        if self._stdout_buf is not None:
            self._stdout_buf.write(text)
        else:
            print(text, end="", flush=True)

    def tick(self) -> None:
        pass

    def stop_stream(self, markdown_text: str | None = None) -> None:
        if self._stream_llm_output and self._stdout_buf is not None:
            self._stdout_buf.flush()
        if self._stream_llm_output and markdown_text:
            print(f"\n{markdown_text}")
        if self._stream_llm_output:
            print()

    # Without a TTY there is no live table, so a CI log gets one line when a step starts and one when it
    # ends: the start line is what shows which step a hung job is stuck on.
    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        if not self._stream_progress:
            return
        label = _span_label(name, index, total)
        self._spans[name] = (label, time.monotonic())
        sys.stderr.write(f"  {label} running…\n")
        sys.stderr.flush()

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        entry = self._spans.pop(name, None)
        if entry is None or not self._stream_progress:
            return
        label, started = entry
        outcome = _span_outcome(
            ok=ok,
            elapsed_s=elapsed_s if elapsed_s is not None else time.monotonic() - started,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            error=error,
        )
        sys.stderr.write(f"{'✓' if ok else '✗'} {label} {outcome}\n")
        sys.stderr.flush()

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        args_str = ", ".join(f"{k}={v!r}" for k, v in (req.tool_args or {}).items())
        call_str = f"{req.tool_name}({args_str})" if args_str else req.tool_name
        sys.stderr.write(f"\n⚠  Confirmation required — agent {req.agent_name!r} wants to call: {call_str}\n")
        sys.stderr.flush()

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        del request_id
        label = "approved" if approved else "denied"
        sys.stderr.write(f"   → {label}\n")
        sys.stderr.flush()


class RichProgressSink:
    """TTY progress table on stderr (per-agent rows); supervisor tokens on stdout.

    Thin domain wrapper around :class:`~abt.output.progress.SpanProgressView`
    — the spinner table, key tracking, and teardown live in the shared
    primitive so ``abt run`` / ``dispatch`` and ``abt test``
    render identical UX.
    """

    def __init__(
        self,
        *,
        stream_llm_output: bool = True,
        stream_progress: bool = True,
        disabled: bool = False,
    ) -> None:
        self._stream_llm_output = stream_llm_output
        self._stream_progress = stream_progress
        self._disabled = disabled
        self._console = Console(stderr=True, highlight=False, soft_wrap=True)
        self._view: SpanProgressView | None = (
            SpanProgressView(console=self._console) if not disabled and stream_progress else None
        )
        self._stdout_buf = _StreamingWordBuffer() if stream_llm_output and not disabled else None

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        if self._view is None:
            return
        self._view.begin(name, _span_label(name, index, total), right="running…")

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        if self._view is None:
            return
        et = elapsed_s if elapsed_s is not None else self._view.elapsed(name)
        # The right column renders markup; an error such as "[/x]" would otherwise raise inside the live display.
        right = _span_outcome(
            ok=ok, elapsed_s=et, input_tokens=input_tokens, output_tokens=output_tokens, error=escape(error)
        )
        self._view.end(name, right=right)

    def append_supervisor_token(self, text: str) -> None:
        if not self._stream_llm_output:
            return
        if self._stdout_buf is not None:
            self._stdout_buf.write(text)
        else:
            print(text, end="", flush=True)

    def append_progress_markdown(self, text: str) -> None:
        if not self._stream_progress or self._disabled:
            return
        if not text.strip():
            return
        self._console.print(text.rstrip(), style="dim", highlight=False, end="\n")

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        del kwargs
        if not self._stream_llm_output:
            return
        if self._stdout_buf is not None:
            self._stdout_buf.write(text)
        else:
            print(text, end="", flush=True)

    def tick(self) -> None:
        pass

    def stop_stream(self, markdown_text: str | None = None) -> None:
        if self._stream_llm_output and self._stdout_buf is not None:
            self._stdout_buf.flush()
        if self._stream_llm_output:
            sys.stdout.write("\n")
            sys.stdout.flush()
        if self._view is not None:
            self._view.stop(close_open_as="interrupted")
            self._view = None
        if self._stream_llm_output and markdown_text:
            print(markdown_text, flush=True)

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        # Stop the Rich spinner so click.confirm can own the terminal cleanly.
        if self._view is not None:
            self._view.stop(close_open_as=None)
            self._view = None
        args_str = ", ".join(f"{k}={v!r}" for k, v in (req.tool_args or {}).items())
        call_str = f"{req.tool_name}({args_str})" if args_str else req.tool_name
        self._console.print(
            f"\n[bold yellow]⚠  Confirmation required[/bold yellow] — "
            f"agent [cyan]{req.agent_name!r}[/cyan] wants to call "
            f"[bold]{call_str}[/bold]",
            highlight=False,
        )

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        del request_id
        label = "[green]approved ✓[/green]" if approved else "[red]denied ✗[/red]"
        self._console.print(f"   → {label}", highlight=False)


class FileOutputSink:
    """File sink that mirrors stream output to disk.

    Opens the file in append mode and writes a short run header so successive invocations
    in the same workspace do not overwrite prior terminal capture (``run_results.json`` still
    reflects only the latest run).
    """

    def __init__(self, output_path: Path, *, run_id: str = "run") -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # Default buffering; we flush each chunk so TeeOutputSink peers see data
        # immediately and readers do not rely on newlines (line-only flush).
        self._handle = output_path.open("a", encoding="utf-8")
        self._closed = False
        try:
            stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._handle.write(f"\n--- abt run log · run_id={run_id} · {stamp} ---\n")
            self._handle.flush()
        except Exception:
            self._handle.close()
            raise

    def _write_stream_chunk(self, text: str) -> None:
        self._handle.write(text)
        # Flush each chunk so TeeOutputSink isolation tests and tail -f see tokens
        # without waiting for buffer fill or stream end.
        self._handle.flush()

    def append_supervisor_token(self, text: str) -> None:
        if self._closed:
            return
        self._write_stream_chunk(text)

    def append_progress_markdown(self, text: str) -> None:
        if self._closed:
            return
        self._write_stream_chunk(text)

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        del kwargs
        if self._closed:
            return
        self._write_stream_chunk(text)

    def tick(self) -> None:
        pass

    def stop_stream(self, markdown_text: str | None = None) -> None:
        if self._closed:
            return
        if markdown_text:
            self._handle.write(f"\n{markdown_text}\n")
        self._handle.write("\n")
        self._handle.flush()
        self._handle.close()
        self._closed = True

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        del name, index, total

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        del name, elapsed_s, input_tokens, output_tokens, ok, error

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        del req

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        del request_id, approved

    def close(self) -> None:
        """Idempotent close (same as :meth:`stop_stream` without trailing markdown)."""
        self.stop_stream(None)

    def __enter__(self) -> FileOutputSink:
        return self

    def __exit__(self, *args: object) -> None:
        if not self._closed:
            self.stop_stream(None)


class TeeOutputSink:
    """Fan-out sink that writes the same output to multiple sinks."""

    def __init__(self, *sinks: RunOutputSink) -> None:
        self._sinks = sinks

    def _each(self, op: str, fn: Callable[[RunOutputSink], None]) -> None:
        for i, sink in enumerate(self._sinks):
            try:
                fn(sink)
            except Exception:
                _sink_log.exception(
                    "TeeOutputSink: %s failed for sink[%d] (%s)",
                    op,
                    i,
                    type(sink).__name__,
                )

    def append_supervisor_token(self, text: str) -> None:
        self._each("append_supervisor_token", lambda s: s.append_supervisor_token(text))

    def append_progress_markdown(self, text: str) -> None:
        self._each("append_progress_markdown", lambda s: s.append_progress_markdown(text))

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        self._each("append_markdown", lambda s: s.append_markdown(text, **kwargs))

    def tick(self) -> None:
        self._each("tick", lambda s: s.tick())

    def stop_stream(self, markdown_text: str | None = None) -> None:
        self._each("stop_stream", lambda s: s.stop_stream(markdown_text))

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        self._each("begin_agent_span", lambda s: s.begin_agent_span(name, index, total))

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        self._each(
            "end_agent_span",
            lambda s: s.end_agent_span(
                name,
                elapsed_s=elapsed_s,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                ok=ok,
                error=error,
            ),
        )

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        self._each("on_confirmation_request", lambda s: s.on_confirmation_request(req))

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        self._each("on_confirmation_resolved", lambda s: s.on_confirmation_resolved(request_id, approved))


class _NodeObserverSink(ConsoleOutputSink):
    """Silent sink that only reports node starts and ends to ``current_node_observer`` (``abt bench``)."""

    def __init__(self, observer: NodeObserver) -> None:
        super().__init__(stream_llm_output=False, stream_progress=False)
        self._observer = observer

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        self._observer(name, True)

    def end_agent_span(self, name: str, **kwargs: Any) -> None:
        self._observer(name, False)


def create_default_run_output_sink(
    *,
    final_response: bool,
    show_llm_output: bool,
    no_progress: bool = False,
) -> RunOutputSink:
    """CLI-style sink: Rich progress on TTY stderr when streaming; else :class:`ConsoleOutputSink`.

    *no_progress* (``--quiet`` / ``--no-progress``) drops the per-node progress rows.
    """
    stream_llm = show_llm_output and not final_response
    stream_prog = not final_response and not no_progress
    if not stream_llm and not stream_prog:
        observer = current_node_observer.get()
        if observer is not None:
            return _NodeObserverSink(observer)
        return ConsoleOutputSink(stream_llm_output=False, stream_progress=False)
    if stderr_tty_for_rich_progress() and stream_prog:
        return RichProgressSink(stream_llm_output=stream_llm, stream_progress=stream_prog)
    return ConsoleOutputSink(stream_llm_output=stream_llm, stream_progress=stream_prog)
