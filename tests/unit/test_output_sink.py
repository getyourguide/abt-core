"""Tests for NullRunOutputSink and ConsoleOutputSink."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.output.sink import (
    ConsoleOutputSink,
    FileOutputSink,
    NullRunOutputSink,
    RichProgressSink,
    RunOutputSink,
    TeeOutputSink,
    _format_elapsed,
    _StreamingWordBuffer,
    create_default_run_output_sink,
    stderr_tty_for_rich_progress,
)


def test_null_sink_is_run_output_sink() -> None:
    assert isinstance(NullRunOutputSink(), RunOutputSink)


def test_console_sink_is_run_output_sink() -> None:
    assert isinstance(ConsoleOutputSink(), RunOutputSink)


def test_file_sink_is_run_output_sink(tmp_path: Path) -> None:
    sink = FileOutputSink(tmp_path / "run.log")
    assert isinstance(sink, RunOutputSink)
    sink.stop_stream()


def test_tee_sink_is_run_output_sink() -> None:
    assert isinstance(TeeOutputSink(NullRunOutputSink(), NullRunOutputSink()), RunOutputSink)


def test_rich_progress_sink_is_run_output_sink() -> None:
    assert isinstance(RichProgressSink(disabled=True), RunOutputSink)


def test_format_elapsed_human_readable() -> None:
    assert _format_elapsed(0.4) == "400ms"
    assert _format_elapsed(2.0) == "2s"
    assert _format_elapsed(1.25) == "1.2s"
    assert _format_elapsed(0.94) == "940ms"
    assert _format_elapsed(1.02) == "1s"


def test_create_default_prefers_console_when_stderr_not_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.output.sink.sys.stderr.isatty", lambda: False)
    s = create_default_run_output_sink(final_response=False, show_llm_output=True)
    assert isinstance(s, ConsoleOutputSink)


def test_create_default_uses_rich_when_stderr_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("abt.output.sink.sys.stderr.isatty", lambda: True)
    s = create_default_run_output_sink(final_response=False, show_llm_output=True)
    assert isinstance(s, RichProgressSink)


def test_stderr_tty_for_rich_false_when_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    assert stderr_tty_for_rich_progress() is False


def test_streaming_word_buffer_flushes_on_max_without_boundary(capsys: pytest.CaptureFixture[str]) -> None:
    buf = _StreamingWordBuffer(max_without_boundary=5)
    buf.write("abcdef")
    buf.flush()
    out = capsys.readouterr().out
    assert "abcdef" in out


def test_rich_sink_progress_span_updates_mock_progress() -> None:
    mock_prog = MagicMock()
    mock_prog.add_task.return_value = 7
    mock_console = MagicMock()
    with patch("abt.output.sink.Console", return_value=mock_console):
        with patch("abt.output.progress.Progress", return_value=mock_prog):
            sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
            sink.begin_agent_span("agent-a", 1, 2)
            mock_prog.add_task.assert_called_once()
            _args, add_kw = mock_prog.add_task.call_args
            assert add_kw.get("right") == "running…"
            sink.end_agent_span("agent-a", ok=True, elapsed_s=1.2, input_tokens=3, output_tokens=4)
            mock_prog.update.assert_called()
            _u_args, upd_kw = mock_prog.update.call_args
            assert "done in" in upd_kw.get("right", "")
            assert "3 in · 4 out" in upd_kw.get("right", "")
            sink.stop_stream()
            mock_prog.stop.assert_called_once()


def test_rich_sink_end_span_failed_empty_error_is_plain_failed() -> None:
    mock_prog = MagicMock()
    mock_prog.add_task.return_value = 3
    with patch("abt.output.sink.Console", return_value=MagicMock()):
        with patch("abt.output.progress.Progress", return_value=mock_prog):
            sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
            sink.begin_agent_span("quiet-fail", 1, 1)
            sink.end_agent_span(
                "quiet-fail",
                ok=False,
                error="",
                input_tokens=0,
                output_tokens=0,
            )
            _u, upd = mock_prog.update.call_args
            assert upd.get("right", "") == "failed"
            sink.stop_stream()


def test_rich_sink_end_span_failed_truncates_error() -> None:
    mock_prog = MagicMock()
    mock_prog.add_task.return_value = 8
    with patch("abt.output.sink.Console", return_value=MagicMock()):
        with patch("abt.output.progress.Progress", return_value=mock_prog):
            sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
            sink.begin_agent_span("fragile", 1, 1)
            sink.end_agent_span(
                "fragile",
                ok=False,
                error="x" * 90,
                input_tokens=0,
                output_tokens=0,
            )
            _u, upd = mock_prog.update.call_args
            assert "failed" in upd.get("right", "")
            assert "…" in upd.get("right", "")
            sink.stop_stream()


def test_rich_sink_end_span_failed_appends_token_suffix() -> None:
    mock_prog = MagicMock()
    mock_prog.add_task.return_value = 9
    with patch("abt.output.sink.Console", return_value=MagicMock()):
        with patch("abt.output.progress.Progress", return_value=mock_prog):
            sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
            sink.begin_agent_span("bad", 1, 1)
            sink.end_agent_span(
                "bad",
                ok=False,
                error="nope",
                input_tokens=7,
                output_tokens=2,
            )
            _u, upd = mock_prog.update.call_args
            right = upd.get("right", "")
            assert "nope" in right
            assert "7 in · 2 out" in right
            sink.stop_stream()


def test_rich_sink_append_progress_markdown_skips_blank() -> None:
    sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
    with patch.object(sink, "_console") as mock_console:
        sink.append_progress_markdown("  \n\t  ")
        mock_console.print.assert_not_called()


def test_rich_sink_disabled_streams_supervisor_via_print(capsys: pytest.CaptureFixture[str]) -> None:
    sink = RichProgressSink(disabled=True, stream_llm_output=True, stream_progress=False)
    sink.append_supervisor_token("direct")
    sink.append_markdown("md")
    out = capsys.readouterr().out
    assert "direct" in out
    assert "md" in out


def test_rich_sink_begin_end_disabled_no_crash() -> None:
    s = RichProgressSink(disabled=True)
    s.begin_agent_span("a", 1, 1)
    s.end_agent_span("a", elapsed_s=0.1, input_tokens=10, output_tokens=5, ok=True)
    s.stop_stream()


def test_rich_sink_stop_stream_one_newline_before_footnote(capsys: pytest.CaptureFixture[str]) -> None:
    """Regression: avoid double blank line between streamed stdout and markdown footnote."""
    sink = RichProgressSink(disabled=True, stream_progress=False)
    sink.append_markdown("body")
    sink.stop_stream("Tokens: 1 in · 0 out")
    out = capsys.readouterr().out
    assert out == "body\nTokens: 1 in · 0 out\n"
    assert "\n\n\n" not in out


def test_console_sink_begin_end_noop(capsys: pytest.CaptureFixture[str]) -> None:
    s = ConsoleOutputSink()
    s.begin_agent_span("x", 1, 2)
    s.end_agent_span("x", elapsed_s=1.0, input_tokens=1, output_tokens=2, ok=True)
    assert capsys.readouterr().out == ""


# NullRunOutputSink — all methods are no-ops
def test_null_sink_methods_noop(capsys) -> None:
    sink = NullRunOutputSink()
    sink.append_supervisor_token("x")
    sink.append_progress_markdown("y")
    sink.append_markdown("z")
    sink.tick()
    sink.stop_stream()
    sink.stop_stream("done")
    assert capsys.readouterr().out == ""


# ConsoleOutputSink
def test_console_sink_writes_supervisor_to_stdout(capsys) -> None:
    sink = ConsoleOutputSink()
    sink.append_supervisor_token("hi ")
    assert capsys.readouterr().out == "hi "


def test_console_sink_flushes_partial_words_on_stop_stream(capsys) -> None:
    sink = ConsoleOutputSink()
    sink.append_supervisor_token("hi")
    sink.stop_stream()
    assert capsys.readouterr().out == "hi\n"


def test_console_sink_writes_progress_to_stderr(capsys) -> None:
    sink = ConsoleOutputSink()
    sink.append_progress_markdown("err")
    assert capsys.readouterr().err == "err"


def test_console_sink_append_markdown(capsys) -> None:
    sink = ConsoleOutputSink()
    sink.append_markdown("md\n")
    assert capsys.readouterr().out == "md\n"


def test_console_sink_tick_noop(capsys) -> None:
    ConsoleOutputSink().tick()
    assert capsys.readouterr().out == ""


def test_console_sink_stop_stream_none_adds_newline(capsys) -> None:
    ConsoleOutputSink().stop_stream()
    assert capsys.readouterr().out == "\n"


def test_console_sink_stop_stream_with_text(capsys) -> None:
    ConsoleOutputSink().stop_stream("Done!")
    assert capsys.readouterr().out == "\nDone!\n\n"


def test_console_sink_stop_stream_explicit_none(capsys) -> None:
    ConsoleOutputSink().stop_stream(None)
    assert capsys.readouterr().out == "\n"


def test_console_sink_can_suppress_llm_output(capsys) -> None:
    sink = ConsoleOutputSink(stream_llm_output=False, stream_progress=True)
    sink.append_supervisor_token("secret")
    sink.append_markdown("chunk")
    sink.stop_stream("done")
    captured = capsys.readouterr()
    assert captured.out == ""


def test_file_sink_second_open_appends_new_header(tmp_path: Path) -> None:
    path = tmp_path / "run.log"
    with FileOutputSink(path, run_id="first") as s1:
        s1.append_markdown("one")
    with FileOutputSink(path, run_id="second") as s2:
        s2.append_markdown("two")
    text = path.read_text(encoding="utf-8")
    assert text.count("abt run log") == 2
    assert "run_id=first" in text
    assert "run_id=second" in text
    assert "one" in text and "two" in text


def test_file_sink_writes_all_events(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "run.log"
    sink = FileOutputSink(path)
    sink.append_supervisor_token("hello")
    sink.append_progress_markdown(" progress")
    sink.append_markdown(" world")
    sink.stop_stream("done")
    contents = path.read_text(encoding="utf-8")
    assert "hello progress world" in contents
    assert "done" in contents


def test_file_sink_stop_stream_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "run.log"
    sink = FileOutputSink(path)
    sink.append_markdown("x")
    sink.stop_stream()
    sink.stop_stream("ignored")
    text = path.read_text(encoding="utf-8")
    assert "abt run log" in text
    assert "x" in text
    assert "ignored" not in text


def test_file_sink_context_manager_closes_handle(tmp_path: Path) -> None:
    path = tmp_path / "orphan.log"
    with FileOutputSink(path) as sink:
        handle = sink._handle
        assert not handle.closed
    assert handle.closed


def test_file_sink_close_closes_handle_without_stop_stream(tmp_path: Path) -> None:
    path = tmp_path / "orphan.log"
    sink = FileOutputSink(path)
    handle = sink._handle
    sink.close()
    assert handle.closed


def test_tee_sink_isolates_inner_sink_failures(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """One broken sink must not block the other (L1: TeeOutputSink failure isolation)."""
    good = FileOutputSink(tmp_path / "ok.log")

    class _Bad(RunOutputSink):
        def append_supervisor_token(self, text: str) -> None:
            raise RuntimeError("boom")

        def append_progress_markdown(self, text: str) -> None:
            pass

        def append_markdown(self, text: str, **kwargs) -> None:
            pass

        def tick(self) -> None:
            pass

        def stop_stream(self, markdown_text: str | None = None) -> None:
            pass

        def begin_agent_span(self, name: str, index: int, total: int) -> None:
            pass

        def end_agent_span(self, name: str, **kwargs) -> None:
            pass

    caplog.set_level(logging.ERROR, logger="abt.output.sink")
    sink = TeeOutputSink(_Bad(), good)
    sink.append_supervisor_token("x")
    assert "x" in (tmp_path / "ok.log").read_text(encoding="utf-8")
    assert "TeeOutputSink" in caplog.text
    assert "append_supervisor_token" in caplog.text
    assert "boom" in caplog.text


def test_tee_sink_fans_out_to_file_and_console(tmp_path: Path, capsys) -> None:
    file_sink = FileOutputSink(tmp_path / "run.log")
    console = ConsoleOutputSink()
    sink = TeeOutputSink(console, file_sink)
    sink.append_supervisor_token("abc")
    sink.append_progress_markdown("def")
    sink.stop_stream()
    captured = capsys.readouterr()
    assert captured.out == "abc\n"
    assert captured.err == "def"
    assert "abc" in (tmp_path / "run.log").read_text(encoding="utf-8")


def _first_span_label(index: int, total: int) -> str:
    mock_prog = MagicMock()
    mock_prog.add_task.return_value = 1
    with patch("abt.output.sink.Console", return_value=MagicMock()):
        with patch("abt.output.progress.Progress", return_value=mock_prog):
            sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
            sink.begin_agent_span("agent-a", index, total)
            sink.stop_stream()
    return str(mock_prog.add_task.call_args.args[0])


def test_rich_sink_labels_a_span_with_its_step_when_there_are_several() -> None:
    assert _first_span_label(2, 7) == "[2/7] agent-a"


def test_rich_sink_omits_the_step_counter_for_a_lone_agent() -> None:
    assert _first_span_label(1, 1) == "agent-a"


def test_rich_sink_shows_an_error_that_looks_like_markup() -> None:
    import io

    from rich.console import Console

    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=200, highlight=False)
    with patch("abt.output.sink.Console", return_value=console):
        sink = RichProgressSink(disabled=False, stream_llm_output=False, stream_progress=True)
        sink.begin_agent_span("a", 1, 2)
        sink.end_agent_span("a", ok=False, error="FileNotFoundError: [Errno 2] no such [/file]")
        sink.stop_stream()
    assert "[Errno 2] no such [/file]" in out.getvalue()


def test_quiet_sink_reports_node_spans_to_the_bound_observer(capsys: pytest.CaptureFixture[str]) -> None:
    from abt.contracts.bench import current_node_observer
    from abt.output.sink import create_default_run_output_sink

    events: list[tuple[str, bool]] = []
    token = current_node_observer.set(lambda node, running: events.append((node, running)))
    try:
        sink = create_default_run_output_sink(final_response=True, show_llm_output=False, no_progress=True)
        sink.begin_agent_span("triage", 0, 2)
        sink.end_agent_span("triage", elapsed_s=1.0, ok=False, error="boom")
    finally:
        current_node_observer.reset(token)
    assert events == [("triage", True), ("triage", False)]
    assert capsys.readouterr().err == ""  # the observer replaces output, it adds none


def test_quiet_sink_without_an_observer_ignores_spans() -> None:
    from abt.output.sink import create_default_run_output_sink

    sink = create_default_run_output_sink(final_response=True, show_llm_output=False, no_progress=True)
    sink.begin_agent_span("triage", 0, 2)  # no observer bound: nothing to report to
    sink.end_agent_span("triage")
