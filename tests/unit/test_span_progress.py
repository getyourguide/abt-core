"""Unit tests for the shared ``SpanProgressView`` primitive."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from rich.progress import Task

from abt.output.progress import (
    SpanProgressView,
    _format_elapsed,
    _RightColumn,
    _span_token_suffix,
    _StatusColumn,
    create_span_progress_view,
    stderr_tty_for_rich_progress,
)


@pytest.fixture(autouse=True)
def _clean_progress_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs with a clean TTY-gating env — isolate from the developer's shell."""
    monkeypatch.delenv("NO_COLOR", raising=False)


def test_format_elapsed_rounds_short_seconds() -> None:
    assert _format_elapsed(0.0) == "0ms"
    assert _format_elapsed(0.4) == "400ms"
    assert _format_elapsed(0.94) == "940ms"
    assert _format_elapsed(1.02) == "1s"
    assert _format_elapsed(1.25) == "1.2s"
    assert _format_elapsed(3.0) == "3s"


def test_span_token_suffix_empty_when_both_zero() -> None:
    assert _span_token_suffix(0, 0) == ""


def test_span_token_suffix_includes_counts_when_positive() -> None:
    s = _span_token_suffix(7, 2)
    assert s.startswith("  ·  ")
    assert "7 in" in s and "2 out" in s


# --- TTY gating ---------------------------------------------------------


def test_stderr_tty_true_when_tty_and_no_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.output.progress.sys.stderr.isatty", lambda: True)
    assert stderr_tty_for_rich_progress() is True


def test_stderr_tty_false_when_not_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.output.progress.sys.stderr.isatty", lambda: False)
    assert stderr_tty_for_rich_progress() is False


def test_stderr_tty_false_when_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("abt.output.progress.sys.stderr.isatty", lambda: True)
    assert stderr_tty_for_rich_progress() is False


# --- Factory ------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"quiet": True},
        {"no_progress": True},
        {"debug": True},
        {"final_response": True},
    ],
)
def test_factory_returns_none_when_cli_flag_silences_progress(
    monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, bool]
) -> None:
    monkeypatch.setattr("abt.output.progress.sys.stderr.isatty", lambda: True)
    assert create_span_progress_view(**kwargs) is None


def test_factory_returns_none_when_stderr_not_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.output.progress.sys.stderr.isatty", lambda: False)
    assert create_span_progress_view() is None


def test_factory_returns_view_on_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.output.progress.sys.stderr.isatty", lambda: True)
    view = create_span_progress_view()
    assert isinstance(view, SpanProgressView)
    view.stop()


# --- begin/end/stop behaviour ------------------------------------------


def _view_with_mock_progress() -> tuple[SpanProgressView, MagicMock]:
    """Construct a view whose internal :class:`rich.Progress` is a MagicMock.

    Returns ``(view, mock_progress)``. The ``Progress`` constructor is patched
    to return the mock, and ``add_task`` returns ``1`` so we can track updates.
    """
    mock_prog = MagicMock()
    mock_prog.add_task.return_value = 1
    with patch("abt.output.progress.Progress", return_value=mock_prog):
        view = SpanProgressView(console=MagicMock())
        view._ensure_progress()
    return view, mock_prog


def test_begin_creates_row_with_running_right_column() -> None:
    view, prog = _view_with_mock_progress()
    view.begin("k", "label")
    prog.add_task.assert_called_once()
    _args, kwargs = prog.add_task.call_args
    assert kwargs.get("right") == "running…"
    view.stop()


def test_begin_is_idempotent_per_key() -> None:
    view, prog = _view_with_mock_progress()
    view.begin("k", "label-1")
    view.begin("k", "label-2")
    assert prog.add_task.call_count == 1
    view.stop()


def test_end_before_begin_is_noop() -> None:
    view, prog = _view_with_mock_progress()
    view.end("unknown", right="done in 1s")
    prog.update.assert_not_called()
    view.stop()


def test_end_updates_row_and_removes_from_active() -> None:
    view, prog = _view_with_mock_progress()
    view.begin("k", "label")
    view.end("k", right="done in 1.4s")
    prog.update.assert_called()
    _args, kwargs = prog.update.call_args
    assert kwargs.get("right") == "done in 1.4s"
    assert kwargs.get("completed") == 1.0
    view.end("k", right="ignored")
    assert prog.update.call_count == 1
    view.stop()


def test_update_right_only_affects_in_flight_row() -> None:
    view, prog = _view_with_mock_progress()
    view.begin("k", "label")
    view.update_right("k", "still going")
    _args, kwargs = prog.update.call_args
    assert kwargs == {"right": "still going"}
    prog.update.reset_mock()
    view.update_right("unknown", "nope")
    prog.update.assert_not_called()
    view.stop()


def test_elapsed_returns_zero_for_unknown_key() -> None:
    view, _ = _view_with_mock_progress()
    assert view.elapsed("never-started") == 0.0
    view.stop()


def test_stop_without_argument_leaves_open_rows_untouched() -> None:
    view, prog = _view_with_mock_progress()
    view.begin("k", "label")
    view.stop()
    prog.update.assert_not_called()
    prog.stop.assert_called_once()


def test_stop_close_open_as_closes_dangling_rows_as_failed() -> None:
    view, prog = _view_with_mock_progress()
    view.begin("k1", "label-1")
    view.begin("k2", "label-2")
    view.stop(close_open_as="interrupted")
    update_rights = [call.kwargs.get("right") for call in prog.update.call_args_list]
    assert update_rights == ["failed (interrupted)", "failed (interrupted)"]
    prog.stop.assert_called_once()


def test_stop_is_safe_when_progress_never_started() -> None:
    """Calling stop on a fresh view (no begin) must not explode or double-stop."""
    view = SpanProgressView(console=MagicMock())
    view.stop()
    view.stop(close_open_as="interrupted")


# --- live elapsed on in-flight rows -----------------------------------------


def _task(right: str, *, elapsed: float, finished: bool = False) -> Task:
    task = Task(
        id=0,
        description="row",
        total=1.0 if finished else None,
        completed=1.0 if finished else 0.0,
        _get_time=lambda: elapsed,
        fields={"right": right},
    )
    task.start_time = 0.0
    if finished:
        task.finished_time = elapsed
    return task


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [(1.2, "running…"), (3.4, "running… 3s"), (59.9, "running… 59s"), (65.0, "running… 1m 05s")],
)
def test_running_row_shows_whole_seconds_once_it_feels_slow(elapsed: float, expected: str) -> None:
    assert _RightColumn().render(_task("running…", elapsed=elapsed)).plain == expected


def test_right_column_leaves_caller_text_untouched() -> None:
    assert _RightColumn().render(_task("3 of 9 cases", elapsed=120.0)).plain == "3 of 9 cases"
    assert _RightColumn().render(_task("done in 4s", elapsed=120.0, finished=True)).plain == "done in 4s"


def test_right_column_renders_markup_from_callers() -> None:
    rendered = _RightColumn().render(_task("[red]2 failed[/red] · 5s", elapsed=1.0))
    assert rendered.plain == "2 failed · 5s"
    assert any("red" in str(span.style) for span in rendered.spans)


@pytest.mark.parametrize(
    ("right", "glyph"),
    [("done in 4s", "✓"), ("failed (bad model)", "✗"), ("failed", "✗"), ("interrupted", "✓")],
)
def test_finished_row_glyph_reflects_the_outcome(right: str, glyph: str) -> None:
    assert _StatusColumn(finished_text="✓").render(_task(right, elapsed=1.0, finished=True)).plain == glyph


def test_running_row_still_spins() -> None:
    assert _StatusColumn(finished_text="✓").render(_task("running…", elapsed=1.0)).plain != "✗"
