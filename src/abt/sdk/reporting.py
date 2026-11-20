"""Public SDK progress reporting (parity with CLI ``CliReporter``).

The CLI exposes compile progress through :class:`abt.cli._reporter.CliReporter`
(rich banners, spinners, stderr-only streaming). Programmatic callers want the
same *signal* but typically not the rich rendering: a Datadog metric per phase,
a JSON line in a log aggregator, a websocket push to a dashboard, etc.

This module exposes a small :class:`CompileReporter` ``Protocol`` with the
classic callback shape (``banner`` / ``step`` / ``cache_hit`` / ``cache_miss``
/ ``compile_done``) and ships a :class:`CallbackCompileReporter` that forwards
every event to a single user callback. Install with
:func:`use_compile_reporter` (a ``contextlib`` context manager) — under the
hood, the reporter is subscribed to the active
:class:`~abt.contracts.events.EventBus` for the duration of the ``with`` block
and unsubscribed on exit, so nested invocations do not leak between requests.

**Which callbacks fire where**

- :func:`abt.bootstrap.bootstrap_project` → ``banner``, ``cache_hit`` /
  ``cache_miss``, ``compile_done``. This is the CLI flow (``abt run`` /
  ``abt compile``) and the recommended SDK entry-point when you want UX
  parity with the CLI.
- :func:`abt.artifacts.compile_manifest` (direct low-level compile) →
  ``cache_hit`` / ``cache_miss``, ``compile_done``. No ``banner`` is
  emitted — it is a CLI-only header line.
- ``step`` is reserved for future phase boundaries and is currently never
  emitted by the framework. Callers should treat it as optional.

Example — emit one metric per compile phase:

.. code-block:: python

    from abt.bootstrap import bootstrap_project
    from abt.sdk.reporting import CallbackCompileReporter, use_compile_reporter

    def on_event(kind: str, payload: dict) -> None:
        datadog.increment(f"abt.compile.{kind}")

    with use_compile_reporter(CallbackCompileReporter(on_event)):
        manifest = bootstrap_project("./my_project")

Event kinds: ``banner``, ``step``, ``cache_hit``, ``cache_miss``,
``compile_done``. These names are stable user-facing contract, independent of
the underlying :class:`~abt.contracts.events.Event` class names on the bus.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from abt.contracts.events import (
    CacheHit,
    CacheMiss,
    CompileBanner,
    CompileFinished,
    CompileStep,
    get_event_bus,
)

__all__ = [
    "CallbackCompileReporter",
    "CompileReporter",
    "use_compile_reporter",
]


class CompileReporter(Protocol):
    """Public compile-progress Protocol (mirror of CLI ``CliReporter`` surface)."""

    def banner(self, msg: str) -> None: ...
    def step(self, msg: str) -> None: ...
    def cache_hit(self, fingerprint_prefix: str) -> None: ...
    def cache_miss(self) -> None: ...
    def compile_done(self, n_agents: int) -> None: ...


@dataclass(frozen=True)
class CallbackCompileReporter:
    """Adapter turning a single callback into a :class:`CompileReporter`.

    The callback receives ``(kind, payload)`` where *kind* is one of
    ``banner``/``step``/``cache_hit``/``cache_miss``/``compile_done`` and
    *payload* is a flat mapping. Exceptions raised by the callback propagate
    — keep user callbacks defensive if they can't afford to fail the compile.
    """

    on_event: Callable[[str, dict[str, Any]], None]

    def banner(self, msg: str) -> None:
        self.on_event("banner", {"message": msg})

    def step(self, msg: str) -> None:
        self.on_event("step", {"message": msg})

    def cache_hit(self, fingerprint_prefix: str) -> None:
        self.on_event("cache_hit", {"fingerprint": fingerprint_prefix})

    def cache_miss(self) -> None:
        self.on_event("cache_miss", {})

    def compile_done(self, n_agents: int) -> None:
        self.on_event("compile_done", {"n_agents": n_agents})


@contextmanager
def use_compile_reporter(rep: CompileReporter | None) -> Iterator[None]:
    """Install *rep* as the active reporter for the body of the ``with`` block.

    Implementation: subscribes *rep*'s method callbacks to the active
    :class:`~abt.contracts.events.EventBus` for each compile-phase event, then
    unsubscribes on exit. Safely nests — each ``with`` installs its own set
    of handlers that are independent of any outer reporter.
    """
    if rep is None:
        yield
        return

    bus = get_event_bus()
    unsubs = [
        bus.subscribe_type(CompileBanner, lambda e: rep.banner(e.message)),
        bus.subscribe_type(CompileStep, lambda e: rep.step(e.message)),
        bus.subscribe_type(CacheHit, lambda e: rep.cache_hit(e.fingerprint_prefix)),
        bus.subscribe_type(CacheMiss, lambda _e: rep.cache_miss()),
        bus.subscribe_type(CompileFinished, lambda e: rep.compile_done(e.n_agents) if e.ok else None),
    ]
    try:
        yield
    finally:
        for u in unsubs:
            u()
