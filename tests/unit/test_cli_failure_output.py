"""What a person sees when a one-shot command fails or runs without a TTY."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from abt.cli._run_common import emit_cli_agent_run_outcome
from abt.infra.cli_logging import (
    cli_file_log_capture,
    configure_cli_logging,
    ephemeral_logs_scope,
    last_cli_log_file,
)
from abt.output.sink import ConsoleOutputSink


@pytest.fixture
def _restore_logging() -> Iterator[None]:
    yield
    logging.basicConfig(force=True)


def _log_a_failure() -> None:
    try:
        raise ConnectionError("boom")
    except ConnectionError:
        logging.getLogger("abt.test").exception("Agent orchestration failed")


@pytest.mark.usefixtures("_restore_logging")
def test_console_keeps_the_message_but_not_the_traceback_while_a_log_file_has_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_cli_logging(debug=False, final_response=False)
    with cli_file_log_capture(tmp_path):
        _log_a_failure()
    err = capsys.readouterr().err
    assert "Agent orchestration failed" in err
    assert "Traceback" not in err
    assert "ConnectionError: boom" in (tmp_path / "logs" / "abt.log").read_text()


@pytest.mark.usefixtures("_restore_logging")
def test_console_keeps_the_traceback_when_nothing_else_records_it(capsys: pytest.CaptureFixture[str]) -> None:
    """``--stateless`` writes no abt.log, so dropping the traceback would lose it entirely."""
    configure_cli_logging(debug=False, final_response=False)
    _log_a_failure()
    assert "ConnectionError: boom" in capsys.readouterr().err


@pytest.mark.usefixtures("_restore_logging")
def test_console_keeps_the_traceback_when_the_log_file_is_temporary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``--stateless`` run captures into a scratch directory that is deleted on exit."""
    configure_cli_logging(debug=False, final_response=False)
    with ephemeral_logs_scope(), cli_file_log_capture(tmp_path):
        _log_a_failure()
        assert last_cli_log_file() is None
    assert "ConnectionError: boom" in capsys.readouterr().err


@pytest.mark.usefixtures("_restore_logging")
@pytest.mark.parametrize(("debug", "console_level"), [(True, None), (False, logging.INFO)])
def test_debug_and_long_running_commands_keep_the_traceback(
    debug: bool, console_level: int | None, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_cli_logging(debug=debug, final_response=False, console_level=console_level)
    _log_a_failure()
    assert "ConnectionError: boom" in capsys.readouterr().err


@pytest.mark.usefixtures("_restore_logging")
def test_traceback_still_reaches_other_handlers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The console formats the same record the file capture does; it must not strip the traceback for that handler."""
    configure_cli_logging(debug=False, final_response=False)
    seen: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(logging.Formatter().format(record))

    logging.getLogger().addHandler(_Capture())
    with cli_file_log_capture(tmp_path):
        _log_a_failure()
    capsys.readouterr()
    assert "ConnectionError: boom" in seen[0]


def test_failed_run_points_at_the_log_file_that_has_the_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with cli_file_log_capture(tmp_path):
        pass
    result = SimpleNamespace(ok=False, footnote="", error="Workflow node 'a' failed: bad model")
    assert emit_cli_agent_run_outcome(result, final_response=False) == 1
    err = capsys.readouterr().err
    assert "bad model" in err
    assert str(tmp_path.resolve() / "logs" / "abt.log") in err and "--debug" in err


def test_failed_run_without_a_log_file_adds_no_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("abt.infra.cli_logging._last_log_file", None)
    assert last_cli_log_file() is None
    result = SimpleNamespace(ok=False, footnote="", error="Workflow node 'a' failed: bad model")
    assert emit_cli_agent_run_outcome(result, final_response=False) == 1
    err = capsys.readouterr().err
    assert "bad model" in err
    assert "Hint" not in err


def test_plain_sink_logs_one_line_per_step_start_and_end(capsys: pytest.CaptureFixture[str]) -> None:
    sink = ConsoleOutputSink(stream_llm_output=False, stream_progress=True)
    sink.begin_agent_span("a", 1, 3)
    sink.end_agent_span("a", elapsed_s=2.0, input_tokens=5, output_tokens=7)
    sink.begin_agent_span("b", 2, 3)
    sink.end_agent_span("b", elapsed_s=0.2, ok=False, error="bad model")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "  [1/3] a running…",
        "✓ [1/3] a done in 2s  ·  5 in · 7 out",
        "  [2/3] b running…",
        "✗ [2/3] b failed (bad model)",
    ]


def test_plain_sink_is_silent_without_progress(capsys: pytest.CaptureFixture[str]) -> None:
    sink = ConsoleOutputSink(stream_llm_output=False, stream_progress=False)
    sink.begin_agent_span("a", 1, 2)
    sink.end_agent_span("a", elapsed_s=1.0)
    assert capsys.readouterr().err == ""
