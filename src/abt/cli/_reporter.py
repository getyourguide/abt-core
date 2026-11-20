"""TTY-friendly compile/run progress via EventBus subscription.

Orthogonal to logging and ``-fr`` / ``-d``: :class:`CliReporter` subscribes to
the compile-phase events on the active :class:`~abt.contracts.events.EventBus`
and renders them as banner / step lines on stderr. There is no ContextVar
handoff.

**Typical usage patterns:**

- *CLI commands* (one-shot processes): call :func:`cli_reporter_from_flags` —
  it creates and auto-subscribes the reporter in a single call. No explicit
  unsubscribe is needed; the subscription dies with the interpreter.
- *Embedded / SDK callers* (long-lived interpreters, tests): call
  :meth:`CliReporter.subscribe_to_bus` directly, keep the returned
  ``close()`` callable, and call it when the scope ends. This avoids
  accumulating subscriptions across repeated invocations on the same bus.
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

import rich_click as click

from abt.contracts.events import (
    CacheHit,
    CacheMiss,
    CompileBanner,
    CompileFinished,
    CompileStep,
    Unsubscribe,
    get_event_bus,
)

try:
    ABT_VERSION = importlib.metadata.version("abt-core")
except importlib.metadata.PackageNotFoundError:
    ABT_VERSION = "0.0.0"


@dataclass
class CliReporter:
    """Lightweight progress lines; disabled when ``quiet``, ``no_progress``, or ``debug``.

    Does not call into print/logging directly from the event workflow —
    :meth:`subscribe_to_bus` installs event handlers that funnel through the
    same :meth:`_echo`.
    """

    quiet: bool = False
    no_progress: bool = False
    final_response: bool = False
    debug: bool = False
    use_color: bool = True
    _unsubs: list[Unsubscribe] = field(default_factory=list, init=False, repr=False)

    def _enabled(self) -> bool:
        if self.quiet or self.no_progress or self.final_response or self.debug:
            return False
        if os.environ.get("NO_COLOR"):
            return True  # still print plain lines
        return True

    def _echo(self, msg: str) -> None:
        """Always emit progress/banner lines to **stderr**.

        Stdout is reserved for machine-readable output (JSON payloads, dry-run
        plans) so mixing progress there would break ``jq`` / ``--json`` pipes.
        """
        if not self._enabled():
            return
        f = sys.stderr
        tty_ok = f.isatty()
        if self.use_color and not os.environ.get("NO_COLOR") and tty_ok:
            click.secho(msg, file=f, err=True)
        else:
            click.echo(msg, file=f, err=True)

    def banner(self, msg: str) -> None:
        self._echo(msg)

    @staticmethod
    def abt_version() -> str:
        """Return the installed ``abt-core`` version string for banners/logs."""
        return ABT_VERSION

    def step(self, msg: str) -> None:
        self._echo(f"  {msg}")

    def cache_hit(self, fingerprint_prefix: str) -> None:
        self.step(f"Manifest cache hit (partial_parse, fp={fingerprint_prefix}…).")

    def cache_miss(self) -> None:
        self.step("Manifest cache miss — compiling.")

    def compile_done(self, n_agents: int) -> None:
        self.step(f"Manifest ready ({n_agents} agents).")

    def subscribe_to_bus(self) -> Callable[[], None]:
        """Subscribe this reporter to the active :class:`EventBus`.

        Returns a ``close()`` callable that unsubscribes every handler. Safe
        to call multiple times — repeated subscriptions register additional
        handlers, and ``close()`` tears down exactly the ones installed here.
        """
        bus = get_event_bus()
        unsubs: list[Unsubscribe] = [
            bus.subscribe_type(CompileBanner, lambda e: self.banner(e.message)),
            bus.subscribe_type(CompileStep, lambda e: self._echo(f"  {e.message}")),
            bus.subscribe_type(CacheHit, lambda e: self.cache_hit(e.fingerprint_prefix)),
            bus.subscribe_type(CacheMiss, lambda e: self.cache_miss()),
            bus.subscribe_type(CompileFinished, lambda e: self.compile_done(e.n_agents) if e.ok else None),
        ]
        self._unsubs.extend(unsubs)

        def _close() -> None:
            for u in unsubs:
                u()
                try:
                    self._unsubs.remove(u)
                except ValueError:
                    pass

        return _close


def setup_cli_reporter(
    *,
    project_root: str,
    command: str,
    cli_overrides: dict[str, object],
    final_response: bool,
    quiet: bool,
    no_progress: bool,
) -> None:
    """Subscribe a :class:`CliReporter` for one CLI invocation unless ``--debug``.

    Shared preamble of the run/dispatch/test shims. Side-effect: the
    reporter auto-subscribes to the active EventBus for compile-phase progress
    rendering; process exit tears down the handler.
    """
    from abt.commands.flags import effective_debug

    scope_debug = effective_debug(None, project_root=project_root, command=command, cli=cli_overrides)
    if not scope_debug:
        cli_reporter_from_flags(
            debug=scope_debug,
            final_response=final_response,
            quiet=quiet,
            no_progress=no_progress,
        )


def cli_reporter_from_flags(
    *,
    debug: bool,
    final_response: bool,
    quiet: bool,
    no_progress: bool,
    subscribe: bool = True,
) -> CliReporter | None:
    """Return a reporter for this invocation, or ``None`` when fully suppressed.

    When *subscribe* is true (the default, matching CLI usage), the returned
    reporter is already attached to the active
    :class:`~abt.contracts.events.EventBus`. The CLI process exits after the
    command finishes, so we don't bother with an explicit unsubscribe — the
    subscription dies with the interpreter.
    """
    if debug:
        return None
    rep = CliReporter(
        quiet=quiet,
        no_progress=no_progress,
        final_response=final_response,
        debug=debug,
        use_color=sys.stderr.isatty(),
    )
    if subscribe:
        rep.subscribe_to_bus()
    return rep
