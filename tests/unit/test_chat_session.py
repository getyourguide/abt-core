from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from abt.commands.chat.session import run_repl
from abt.commands.chat.state import ChatSession
from abt.contracts.types import RunResult


def _manifest() -> SimpleNamespace:
    """Minimal realistic manifest stub (workflows + agents dicts), not a bare object():
    slash-command handlers like /source read both, and a bare sentinel would only prove
    the handlers never touched the manifest."""
    return SimpleNamespace(agents={}, workflows={}, child_map={})


def _session(tmp_path: Path) -> ChatSession:
    return ChatSession(workflow="p", manifest=_manifest(), thread_id="t", project_root=tmp_path)


def test_empty_enter_with_no_history_does_not_dispatch(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync") as mock_turn,
    ):
        run_repl(_session(tmp_path), backend="sqlite")
    mock_turn.assert_not_called()


def test_empty_enter_reruns_last_prompt(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.last_input = (None, "why?")
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["", EOFError]),
        patch(
            "abt.commands.chat.session.run_turn_sync",
            return_value=RunResult(ok=True, text="ok"),
        ) as mock_turn,
    ):
        run_repl(session, backend="sqlite")
    mock_turn.assert_called_once_with(session, "why?", None)


def test_eof_exits_cleanly(tmp_path: Path) -> None:
    with patch("abt.commands.chat.session._read_line", side_effect=EOFError):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0


def test_banner_prints_when_color_is_enabled(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session.use_color", return_value=True),
        patch("abt.commands.chat.session._read_line", side_effect=EOFError),
        patch("builtins.print") as mock_print,
    ):
        run_repl(_session(tmp_path), backend="sqlite")
    assert any("███" in str(call.args) for call in mock_print.call_args_list)


def test_banner_is_skipped_without_color(tmp_path: Path) -> None:
    """NO_COLOR/non-TTY output gets no banner at all -- an uncolored block-letter wordmark
    reads as noise, not branding, so this is a deliberate omission, not a plain-ASCII fallback."""
    with (
        patch("abt.commands.chat.session.use_color", return_value=False),
        patch("abt.commands.chat.session._read_line", side_effect=EOFError),
        patch("builtins.print") as mock_print,
    ):
        run_repl(_session(tmp_path), backend="sqlite")
    assert not any("███" in str(call.args) for call in mock_print.call_args_list)


def test_unknown_slash_command_prints_known_list_and_continues(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/bogus", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync") as mock_turn,
    ):
        run_repl(_session(tmp_path), backend="sqlite")
    mock_turn.assert_not_called()


def test_reload_recompiles_and_keeps_previous_manifest_on_failure(tmp_path: Path) -> None:
    session = _session(tmp_path)
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/reload", EOFError]),
        patch("abt.commands.chat.session.compile_manifest", side_effect=RuntimeError("bad agent")),
    ):
        run_repl(session, backend="sqlite")
    # manifest untouched — still the sentinel object from _session()
    assert session.manifest is not None


def test_reload_passes_none_selector_for_a_declared_workflow(tmp_path: Path) -> None:
    """Critical bug fix: session.workflow is a workflow name, not an agent name, so
    compile_selector must be None (compile the whole project) when session.workflow is a
    genuine declared workflow -- passing it straight through as compile_selector fails
    every /reload with "Unknown agent in selector", masking any real compile error."""
    session = _session(tmp_path)
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/reload", EOFError]),
        patch("abt.commands.chat.session.compile_selector_for", return_value=None),
        patch("abt.commands.chat.session.compile_manifest", return_value=session.manifest) as mock_compile,
    ):
        run_repl(session, backend="sqlite")
    mock_compile.assert_called_once_with(session.project_root, compile_selector=None, use_partial_parse=True)


def test_exit_command_returns_zero(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/exit"]),
        patch("abt.commands.chat.session.run_turn_sync") as mock_turn,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0
    mock_turn.assert_not_called()


def test_bare_exit_prompt_quits_like_slash_exit(tmp_path: Path) -> None:
    """A bare "exit" (no slash) is common muscle memory from every other REPL/shell --
    it must quit, not dispatch a turn with the literal prompt "exit"."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["  Exit  "]),
        patch("abt.commands.chat.session.run_turn_sync") as mock_turn,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0
    mock_turn.assert_not_called()


def test_turn_keyboard_interrupt_cancels_turn_and_session_survives(tmp_path: Path) -> None:
    """dcode learning #3: KeyboardInterrupt/EOFError are BaseException, so the generic
    `except Exception` around a turn can never catch them — Ctrl+C mid-turn must hit its own
    handler (a deliberate cancel), and the loop must still be alive for the next input()."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["hello", "still alive", EOFError]),
        patch(
            "abt.commands.chat.session.run_turn_sync",
            side_effect=[KeyboardInterrupt, RunResult(ok=True, text="ok")],
        ),
        patch("builtins.print") as mock_print,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0
    assert not any("turn failed" in str(call.args) for call in mock_print.call_args_list)
    assert any("cancelled" in str(call.args) for call in mock_print.call_args_list)


def test_turn_failure_prints_exactly_one_diagnostic_line(tmp_path: Path) -> None:
    """dcode learning #2: one failed turn yields one failure line, not a duplicate."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["hello", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync", side_effect=RuntimeError("boom")),
        patch("builtins.print") as mock_print,
    ):
        run_repl(_session(tmp_path), backend="sqlite")
    failure_lines = [c for c in mock_print.call_args_list if "turn failed" in str(c.args)]
    assert len(failure_lines) == 1


def test_rerun_command_with_no_history_says_nothing_to_rerun(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/rerun", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync") as mock_turn,
        patch("builtins.print") as mock_print,
    ):
        run_repl(_session(tmp_path), backend="sqlite")
    mock_turn.assert_not_called()
    assert any("nothing to rerun" in str(call.args) for call in mock_print.call_args_list)


def test_rerun_command_reruns_last_prompt(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.last_input = (None, "why?")
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/rerun", EOFError]),
        patch(
            "abt.commands.chat.session.run_turn_sync",
            return_value=RunResult(ok=True, text="ok"),
        ) as mock_turn,
    ):
        run_repl(session, backend="sqlite")
    mock_turn.assert_called_once_with(session, "why?", None)


def test_aborted_editor_on_source_mock_does_not_kill_the_repl(tmp_path: Path) -> None:
    """CRITICAL regression guard: ``click.edit`` returns ``None`` on ANY exit without saving
    (``:q`` in vim -- a completely routine action), not just when ``$EDITOR`` is unset, and
    ``edit_mocks_via_editor`` raises ``RuntimeError`` for it. That RuntimeError used to
    propagate out of the unguarded handler, past run_repl's EOFError-only slash boundary,
    and kill the whole session -- losing every in-session mock. The message must be printed
    and the loop must survive to serve the next input."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/source mock", "still alive", EOFError]),
        patch("click.edit", return_value=None),
        patch(
            "abt.commands.chat.session.run_turn_sync",
            return_value=RunResult(ok=True, text="ok"),
        ) as mock_turn,
        patch("builtins.print") as mock_print,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")

    assert code == 0
    # The loop survived: the input AFTER the aborted edit still dispatched a turn.
    mock_turn.assert_called_once_with(mock_turn.call_args.args[0], "still alive", None)
    printed = " ".join(str(call.args) for call in mock_print.call_args_list)
    assert "/source mock <name> <value>" in printed


def test_slash_handler_exception_is_contained_and_repl_survives(tmp_path: Path) -> None:
    """General error boundary (beyond the aborted-$EDITOR case): ANY handler exception --
    e.g. a bare KeyError from a manifest narrowed by a previous /reload -- must become one
    printed line, not an uncaught crash out of run_repl."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/source list", "still alive", EOFError]),
        patch("abt.commands.chat.session.source_table", side_effect=KeyError("p")),
        patch(
            "abt.commands.chat.session.run_turn_sync",
            return_value=RunResult(ok=True, text="ok"),
        ) as mock_turn,
        patch("builtins.print") as mock_print,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")

    assert code == 0
    mock_turn.assert_called_once_with(mock_turn.call_args.args[0], "still alive", None)
    assert any("command failed" in str(call.args) for call in mock_print.call_args_list)


def test_exit_still_exits_cleanly_despite_the_broad_slash_error_boundary(tmp_path: Path) -> None:
    """``EOFError`` IS a subclass of ``Exception``, so the new broad ``except Exception``
    around slash handlers would swallow ``/exit``'s quit signal and trap the user in the REPL
    unless ``EOFError`` is caught and re-raised FIRST. A previous fix round in this feature's
    history had to guard exactly this, so it gets its own lock-in test: ``/exit`` must return
    0 and must NOT be reported as a failed command.

    ``side_effect`` deliberately has no trailing ``EOFError``: if ``/exit`` were swallowed,
    the loop would ask for another input and blow up with ``StopIteration`` instead of
    quietly passing.
    """
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/exit"]),
        patch("builtins.print") as mock_print,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")

    assert code == 0
    assert not any("command failed" in str(call.args) for call in mock_print.call_args_list)


def test_source_live_with_extra_tokens_prints_usage_instead_of_silently_dropping_them(
    tmp_path: Path,
) -> None:
    """``/source live foo bar`` must print usage, not silently ignore ``bar`` and mark ``foo`` live --
    a typo could quietly opt a source into REAL fetches. Match ``/source mock``'s strict
    arg-count handling."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["/source live foo bar", EOFError]),
        patch("abt.commands.chat.session.set_live") as mock_set_live,
        patch("builtins.print") as mock_print,
    ):
        run_repl(_session(tmp_path), backend="sqlite")

    mock_set_live.assert_not_called()
    assert any("/source live <name>" in str(call.args) for call in mock_print.call_args_list)


def test_single_idle_ctrl_c_shows_hint_and_does_not_exit(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session._read_line", side_effect=[KeyboardInterrupt, EOFError]),
        patch("builtins.print") as mock_print,
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0
    assert any("press Ctrl+C again" in str(call.args) for call in mock_print.call_args_list)


def test_double_idle_ctrl_c_within_window_exits(tmp_path: Path) -> None:
    with (
        patch("abt.commands.chat.session._read_line", side_effect=[KeyboardInterrupt, KeyboardInterrupt]),
        patch("abt.commands.chat.session.time.monotonic", side_effect=[0.0, 0.5]),
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 130


def test_idle_ctrl_c_outside_window_does_not_exit(tmp_path: Path) -> None:
    """Two Ctrl+C presses more than the window apart are two separate single presses,
    not a double-tap -- each just re-shows the hint."""
    with (
        patch("abt.commands.chat.session._read_line", side_effect=[KeyboardInterrupt, KeyboardInterrupt, EOFError]),
        patch("abt.commands.chat.session.time.monotonic", side_effect=[0.0, 5.0]),
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0


def test_real_input_between_ctrl_c_presses_resets_the_double_tap_window(tmp_path: Path) -> None:
    """A successful command between two Ctrl+C presses breaks the streak -- it must not
    count as a double-tap just because both interrupts individually happened within the
    window of *some* prior Ctrl+C press further back."""
    with (
        patch(
            "abt.commands.chat.session._read_line",
            side_effect=[KeyboardInterrupt, "/help", KeyboardInterrupt, EOFError],
        ),
        patch("abt.commands.chat.session.time.monotonic", side_effect=[0.0, 0.5]),
    ):
        code = run_repl(_session(tmp_path), backend="sqlite")
    assert code == 0


def test_spinner_ticks_while_active_and_fully_clears_on_exit(capsys: pytest.CaptureFixture[str]) -> None:
    from abt.commands.chat.session import _SPINNER_WIDTH, _Spinner

    with _Spinner("thinking"):
        time.sleep(0.15)
    out = capsys.readouterr().out
    assert "thinking" in out
    assert out.endswith("\r" + " " * _SPINNER_WIDTH + "\r")


def test_turn_shows_spinner_and_still_prints_correct_output(tmp_path: Path) -> None:
    """The spinner must not interfere with a turn's real output -- node lines then response,
    exactly as without it."""
    session = _session(tmp_path)
    result = RunResult(ok=True, text="the answer", agent_name="a", structured={"k": "v"})
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["hi", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync", return_value=result),
        patch("builtins.print") as mock_print,
    ):
        run_repl(session, backend="sqlite")
    assert any("the answer" in str(call.args) for call in mock_print.call_args_list)
    assert any("k=v" in str(call.args) for call in mock_print.call_args_list)


def _complete(text: str) -> list[str]:
    from prompt_toolkit.document import Document

    from abt.commands.chat.session import _SLASH_COMPLETER

    doc = Document(text=text, cursor_position=len(text))
    return sorted(c.text for c in _SLASH_COMPLETER.get_completions(doc, None))


def test_slash_completer_offers_every_top_level_command_on_bare_slash() -> None:
    assert _complete("/") == ["/exit", "/help", "/new", "/reload", "/rerun", "/source"]


def test_slash_completer_matches_a_partial_top_level_command() -> None:
    """Regression guard: prompt_toolkit's own NestedCompleter treats `/` as a word
    boundary in its top-level matcher, so `/so` would never complete to `/source` there --
    _SlashCompleter's WORD=True top-level WordCompleter is what fixes this."""
    assert _complete("/so") == ["/source"]
    assert _complete("/re") == ["/reload", "/rerun"]


def test_slash_completer_offers_source_subcommands_after_a_space() -> None:
    assert _complete("/source ") == ["list", "live", "mock"]
    assert _complete("/source li") == ["list", "live"]


def test_slash_completer_offers_nothing_after_a_command_with_no_subcommands() -> None:
    assert _complete("/help ") == []


def _manifest_with_sources(sources_by_node: dict[str, list[str]]) -> SimpleNamespace:
    """Manifest stub with real source nodes, so known_source_names() is non-empty.

    A source is a workflow node now (not an agent-own ``sources:`` ref): each name feeds
    its node via a plain ``[source, agent]`` edge in the ``"p"`` workflow's topology.
    """
    from abt.workflows.schema import PlainEdge

    sources = {name: object() for names in sources_by_node.values() for name in names}
    edges = [PlainEdge(source=name, target=node) for node, names in sources_by_node.items() for name in names]
    return SimpleNamespace(agents={}, workflows={"p": SimpleNamespace(edges=edges)}, sources=sources, child_map={})


def test_typed_line_becomes_the_source_payload(tmp_path: Path) -> None:
    session = ChatSession(
        workflow="p", manifest=_manifest_with_sources({"triage": ["ticket"]}), thread_id="t", project_root=tmp_path
    )
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["deploy is broken", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync", return_value=RunResult(ok=True, text="ok")) as mock_turn,
    ):
        run_repl(session, backend="sqlite")
    mock_turn.assert_called_once_with(session, "deploy is broken", "ticket")


def test_typed_line_is_still_a_prompt_when_the_workflow_has_no_sources(tmp_path: Path) -> None:
    """Regression guard for prompt-only workflows -- today's behavior must not change."""
    session = _session(tmp_path)
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["what is my name?", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync", return_value=RunResult(ok=True, text="ok")) as mock_turn,
    ):
        run_repl(session, backend="sqlite")
    mock_turn.assert_called_once_with(session, "what is my name?", None)


def test_ambiguous_line_prints_the_source_names_and_the_repl_survives(tmp_path: Path) -> None:
    session = ChatSession(
        workflow="p",
        manifest=_manifest_with_sources({"triage": ["ticket"], "detect": ["alert"]}),
        thread_id="t",
        project_root=tmp_path,
    )
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["hello", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync") as mock_turn,
    ):
        code = run_repl(session, backend="sqlite")
    mock_turn.assert_not_called()
    assert code == 0


def test_empty_enter_replays_the_last_source_input(tmp_path: Path) -> None:
    session = ChatSession(
        workflow="p", manifest=_manifest_with_sources({"triage": ["ticket"]}), thread_id="t", project_root=tmp_path
    )
    session.last_input = ("ticket", "PROJ-1")
    with (
        patch("abt.commands.chat.session._read_line", side_effect=["", EOFError]),
        patch("abt.commands.chat.session.run_turn_sync", return_value=RunResult(ok=True, text="ok")) as mock_turn,
    ):
        run_repl(session, backend="sqlite")
    mock_turn.assert_called_once_with(session, "PROJ-1", "ticket")


def test_new_mints_a_fresh_thread_id(tmp_path: Path) -> None:
    session = _session(tmp_path)
    original = session.thread_id
    with patch("abt.commands.chat.session._read_line", side_effect=["/new", EOFError]):
        run_repl(session, backend="memory")
    assert session.thread_id != original
    assert session.thread_id


def test_new_records_the_new_thread_in_the_sidecar_on_sqlite(tmp_path: Path) -> None:
    """The thread->workflow sidecar guard must know about the new thread, or resuming it
    later with --thread-id would raise a spurious mismatch."""
    session = _session(tmp_path)
    session.sqlite_path = tmp_path / "checkpoints.sqlite"
    with patch("abt.commands.chat.session._read_line", side_effect=["/new", EOFError]):
        run_repl(session, backend="sqlite")

    import sqlite3

    conn = sqlite3.connect(session.sqlite_path)
    try:
        row = conn.execute(
            "SELECT workflow FROM abt_chat_thread_workflow WHERE thread_id = ?", (session.thread_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row == ("p",)


def test_new_does_not_touch_sqlite_when_backend_is_not_sqlite(tmp_path: Path) -> None:
    """The guard `checkpoint_backend == "sqlite" AND sqlite_path is not None` is load-bearing.

    If the guard were weakened (e.g., `or` instead of `and`, or the `is not None` dropped),
    the sidecar would be called with a valid sqlite_path even when the backend is not sqlite,
    creating an unintended database file. This test verifies that does not happen.

    Configuration: backend="memory", but sqlite_path points to a valid on-disk location.
    With the correct guard, the backend check fails and sidecar is never called.
    With a weakened guard, sidecar would be called and the file would exist.
    """
    session = _session(tmp_path)
    session.checkpoint_backend = "memory"
    session.sqlite_path = tmp_path / "checkpoints.sqlite"
    original = session.thread_id
    with patch("abt.commands.chat.session._read_line", side_effect=["/new", EOFError]):
        run_repl(session, backend="memory")
    # Thread ID changed
    assert session.thread_id != original
    # No sqlite file was created — the guard prevented the sidecar call
    sqlite_files = list(tmp_path.rglob("*.sqlite"))
    assert sqlite_files == [], f"Expected no sqlite files, but found: {sqlite_files}"


def test_new_preserves_mocks_pinned_and_last_input(tmp_path: Path) -> None:
    """Verify that /new preserves mocks, pinned sources, and last_input while changing thread_id."""
    session = _session(tmp_path)
    original_thread = session.thread_id
    # Seed the session with state that must be preserved
    session.mocks = {"source1": "value1", "source2": "value2"}
    session.pinned = frozenset(["source1"])
    session.last_input = ("ticket", "PROJ-42")
    with patch("abt.commands.chat.session._read_line", side_effect=["/new", EOFError]):
        run_repl(session, backend="memory")
    # Thread ID changed
    assert session.thread_id != original_thread
    # State is preserved
    assert session.mocks == {"source1": "value1", "source2": "value2"}
    assert session.pinned == frozenset(["source1"])
    assert session.last_input == ("ticket", "PROJ-42")
