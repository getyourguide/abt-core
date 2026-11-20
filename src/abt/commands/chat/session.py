"""The `abt chat` REPL: input loop, slash-command dispatch, /reload, /rerun."""

from __future__ import annotations

import asyncio
import itertools
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable

from prompt_toolkit import prompt as _pt_prompt
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, WordCompleter
from prompt_toolkit.document import Document

from abt.artifacts.compile import compile_manifest
from abt.commands.chat.sources import (
    edit_mocks_via_editor,
    resolve_typed_input,
    set_live,
    set_mock,
    source_table,
    unpinned_source_names,
)
from abt.commands.chat.state import ChatSession, compile_selector_for, resolve_or_record_workflow_for_thread
from abt.commands.chat.turn import render_node_lines, run_turn
from abt.contracts.types import RunResult
from abt.infra.terminal_style import styled, use_color

_BANNER = r"""
 █████╗ ██████╗ ████████╗
██╔══██╗██╔══██╗╚══██╔══╝
███████║██████╔╝   ██║
██╔══██║██╔══██╗   ██║
██║  ██║██████╔╝   ██║
╚═╝  ╚═╝╚═════╝    ╚═╝
""".strip("\n")


def _print_banner() -> None:
    """Print the `abt chat` wordmark once at session start -- purely cosmetic, and skipped
    entirely under NO_COLOR/non-color output rather than falling back to plain ASCII, since
    an uncolored block-letter banner reads as noise, not branding."""
    if use_color():
        print(styled(_BANNER, fg="cyan", bold=True, use_c=True))
        print()


def run_turn_sync(session: ChatSession, text: str, source_name: str | None = None) -> RunResult:
    return asyncio.run(run_turn(session, text, source_name=source_name))


_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_SPINNER_WIDTH = 24


class _Spinner:
    """Ticking "<frame> thinking... <elapsed>s" line for the duration of one turn.

    Deliberately NOT Rich's Live renderer: turn.py's output_sink is silenced precisely
    because a second live-rendering surface competing with this REPL's plain input()-based
    prompt corrupted the terminal (see the fix for that). This writes one \\r-anchored line
    from a background thread and fully clears it on exit, so nothing else ever has to
    coexist with it -- there is no window where both this and a turn's real output are
    on screen together.
    """

    def __init__(self, message: str = "thinking") -> None:
        self._message = message
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._tick, daemon=True)

    def _tick(self) -> None:
        start = time.monotonic()
        for frame in itertools.cycle(_SPINNER_FRAMES):
            if self._stop.is_set():
                break
            elapsed = time.monotonic() - start
            sys.stdout.write(f"\r{frame} {self._message}… {elapsed:0.1f}s".ljust(_SPINNER_WIDTH))
            sys.stdout.flush()
            self._stop.wait(0.08)

    def __enter__(self) -> _Spinner:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(timeout=1)
        sys.stdout.write("\r" + " " * _SPINNER_WIDTH + "\r")
        sys.stdout.flush()


def _print_source_target_line(session: ChatSession) -> None:
    """The banner line telling the user what a bare typed line currently routes to.

    Shared by run_repl's startup banner and /reload (Finding 4): a reload can change the
    source universe (e.g. 1 source -> 2, or vice versa) by picking up an edited manifest,
    and the banner printed once before the loop would otherwise go stale.
    """
    targets = unpinned_source_names(session)
    if len(targets) == 1:
        print(f"type to set source · {targets[0]}")
    elif targets:
        print(f"type `<name>: value` · {', '.join(targets)}")


def _cmd_help(session: ChatSession, _args: str) -> None:
    print("/source list|mock|live · /new · /reload · /rerun · /help · /exit")


def _cmd_exit(session: ChatSession, _args: str) -> None:
    raise EOFError


def _cmd_reload(session: ChatSession, _args: str) -> None:
    # THE shared decision, not a second copy of it: compile_selector_for is the one place
    # that knows a workflow name compiles under the `workflow:` sigil while an agent name
    # passes through bare. abt.cli.chat's startup compile calls the same function, so the two call
    # sites cannot diverge.
    compile_selector = compile_selector_for(session.project_root, session.workflow)
    try:
        session.manifest = compile_manifest(
            session.project_root, compile_selector=compile_selector, use_partial_parse=True
        )
        print("compiled")
        _print_source_target_line(session)
    except Exception as exc:
        print(f"compile failed · {exc}\n  keeping previous manifest — fix and /reload again")


def _cmd_rerun(session: ChatSession, _args: str) -> None:
    """Reruns session.last_input, or reports there is nothing to rerun. Shared by the
    explicit /rerun command and by run_repl's empty-Enter shortcut, so both paths behave
    identically."""
    if session.last_input is None:
        print("nothing to rerun yet")
        return
    source_name, text = session.last_input
    _run_one_turn(session, text, source_name)


def _cmd_source_mock(session: ChatSession, parts: list[str]) -> None:
    if len(parts) == 1:
        print(edit_mocks_via_editor(session))
        return
    if len(parts) == 3:
        try:
            set_mock(session, parts[1], parts[2])
            print(f"✓ {parts[1]} mocked")
        except ValueError as exc:
            print(str(exc))
        return
    print("/source mock [<name> <value>]")


def _cmd_source_live(session: ChatSession, parts: list[str]) -> None:
    if len(parts) != 2:
        print("/source live <name>")
        return
    try:
        set_live(session, parts[1])
        print(f"✓ {parts[1]} is live")
    except ValueError as exc:
        print(str(exc))


def _cmd_source(session: ChatSession, args: str) -> None:
    parts = args.split(maxsplit=2)
    if not parts or parts[0] == "list":
        for name, node, state, preview in source_table(session):
            print(f"{name:<10} {node:<10} {state:<7} {preview}")
        return
    if parts[0] == "mock":
        _cmd_source_mock(session, parts)
        return
    if parts[0] == "live":
        _cmd_source_live(session, parts)
        return
    print("/source list|mock|live")


def _cmd_new(session: ChatSession, _args: str) -> None:
    """Start a fresh conversation thread, keeping the workflow, mocks and pins.

    Long source-driven sessions accumulate every past ``<source>`` block in history (the
    payload is inlined INTO the user message -- that is what makes memory work at all), so
    the context window fills. Without this the only reset is killing the process.
    """
    session.thread_id = uuid.uuid4().hex[:8]
    if session.checkpoint_backend == "sqlite" and session.sqlite_path is not None:
        resolve_or_record_workflow_for_thread(session.sqlite_path, session.thread_id, session.workflow)
    print(f"thread {session.thread_id}")


_COMMANDS: dict[str, Callable[[ChatSession, str], None]] = {
    "/help": _cmd_help,
    "/exit": _cmd_exit,
    "/reload": _cmd_reload,
    "/rerun": _cmd_rerun,
    "/source": _cmd_source,
    "/new": _cmd_new,
}


class _SlashCompleter(Completer):
    """Two-level command completer: top-level slash commands, then one command's own
    subcommands after a space. Not prompt_toolkit's own `NestedCompleter`: its top-level
    matching hardcodes a plain `WordCompleter` that treats `/` as a word boundary, so typing
    `/so` never completes to `/source` -- only the text *after* the `/` is ever compared,
    and no option here has a bare word like "so" to match against. `WORD=True` here makes
    the whole punctuation-inclusive token the match unit instead, fixing exactly that.
    """

    def __init__(self, options: dict[str, set[str] | None]) -> None:
        self._options = options
        self._top = WordCompleter(list(options), WORD=True, ignore_case=True)

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        text = document.text_before_cursor.lstrip()
        if " " not in text:
            yield from self._top.get_completions(document, complete_event)
            return
        first, _, rest = text.partition(" ")
        sub_options = self._options.get(first)
        if not sub_options:
            return
        rest = rest.lstrip()
        move = len(text) - len(rest)
        sub_document = Document(rest, cursor_position=document.cursor_position - move)
        yield from WordCompleter(sorted(sub_options), ignore_case=True).get_completions(sub_document, complete_event)


# Built from _COMMANDS' own keys (single source of truth -- a new command added to the
# dispatch table is completable for free, nothing to keep in sync by hand) plus one manual
# nesting level for /source's own subcommands, which _COMMANDS has no visibility into.
_SLASH_COMPLETER = _SlashCompleter(
    {name: ({"list", "mock", "live"} if name == "/source" else None) for name in _COMMANDS}
)


def _read_line() -> str:
    """The REPL's one input call: an arrow-navigable dropdown of slash commands appears
    as soon as the line starts with `/`, backed by prompt_toolkit (drop-in for input() here
    -- Ctrl+C raises KeyboardInterrupt, Ctrl+D/EOF raises EOFError, same as input())."""
    return _pt_prompt("> ", completer=_SLASH_COMPLETER, complete_while_typing=True).strip()


def _dispatch_slash(session: ChatSession, line: str) -> None:
    """Runs the slash command named by *line*. `/exit`'s handler raises EOFError to
    signal quitting — callers must catch EOFError around this call (not just around
    input()) so /exit exits cleanly through the same path as real EOF."""
    name, _, args = line.partition(" ")
    handler = _COMMANDS.get(name)
    if handler is None:
        print("/source list|mock|live · /new · /reload · /rerun · /help · /exit")
        return
    try:
        handler(session, args.strip())
    except EOFError:
        # ORDER MATTERS: EOFError IS a subclass of Exception, so the broad handler below
        # would otherwise swallow /exit's quit signal and trap the user in the REPL. Re-raise
        # it FIRST so it reaches run_repl's exit-0 path untouched.
        raise
    except Exception as exc:
        # Error boundary for slash commands, as turns have. An aborted $EDITOR on `/source mock`
        # (click.edit returns None on any no-save exit, e.g. `:q`) must not end run_repl and lose every
        # in-session mock, so any handler failure is one printed line and the loop survives.
        print(f"command failed · {exc}")


def _print_turn(result: RunResult) -> None:
    for line in render_node_lines(result):
        print(f"  {line}")
    print()
    print(result.text)


def _run_one_turn(session: ChatSession, text: str, source_name: str | None = None) -> None:
    try:
        with _Spinner():
            result = run_turn_sync(session, text, source_name)
    except KeyboardInterrupt:
        # dcode learning #3: KeyboardInterrupt/EOFError are BaseException, never caught by
        # `except Exception` below — this arm exists so Ctrl+C mid-turn is a deliberate,
        # visible cancellation rather than an uncaught crash out of run_repl.
        print("\nturn cancelled")
        return
    except Exception as exc:
        # Sole diagnostic boundary for a turn failure (dcode learning #2) — turn.py must let
        # exceptions propagate here rather than logging them itself, so this is ever printed once.
        print(f"turn failed · {exc}")
        return
    _print_turn(result)


def run_repl(session: ChatSession, *, backend: str) -> int:
    """Run the input loop until EOF//exit; returns a process exit code.

    *backend* is only the banner's label for where state lives; what a turn actually
    dispatches against is ``session.checkpoint_backend`` (chat.py feeds both from one
    resolved value so they cannot drift).
    """
    _print_banner()
    print(f"abt chat · {session.workflow}")
    _print_source_target_line(session)
    print(f"thread {session.thread_id} · {backend} · exposures skipped\n")
    last_interrupt: float | None = None
    _DOUBLE_INTERRUPT_WINDOW_S = 2.0
    while True:
        try:
            line = _read_line()
        except EOFError:
            return 0
        except KeyboardInterrupt:
            now = time.monotonic()
            if last_interrupt is not None and now - last_interrupt < _DOUBLE_INTERRUPT_WINDOW_S:
                print()
                return 130
            last_interrupt = now
            print(f"\npress Ctrl+C again within {_DOUBLE_INTERRUPT_WINDOW_S:.0f}s to quit, or /exit")
            continue
        last_interrupt = None  # any real input resets the double-tap window

        if line.strip().lower() == "exit":
            # A bare "exit" (no slash) is a common typo/muscle-memory from every other
            # REPL and shell -- treat it exactly like `/exit` rather than dispatching a
            # turn with the literal prompt "exit".
            line = "/exit"

        if not line:
            _cmd_rerun(session, "")
            continue
        elif line.startswith("/"):
            try:
                _dispatch_slash(session, line)
            except EOFError:
                return 0
            continue

        # A typed line is the workflow's INPUT, not necessarily its prompt: with sources
        # declared it becomes a source payload and the workflow's own compiled prompt runs.
        # resolve_typed_input owns that decision (and the ValueError when it is ambiguous);
        # the REPL just prints and survives, same as any other bad line.
        try:
            source_name, text = resolve_typed_input(session, line)
        except ValueError as exc:
            print(str(exc))
            continue
        _run_one_turn(session, text, source_name)
