"""Typed event hierarchy and EventBus.

Every framework event is a frozen ``msgspec.Struct`` — fast serialization,
zero overhead when no subscribers are listening. The ``EventBus`` is
context-var-scoped so tests can assert on event streams without global state.

Dependencies: stdlib + msgspec only.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import time
from collections.abc import Callable, Iterator
from typing import Any

import msgspec

# stdlib logger, not ``abt.log``: abt.contracts is the import floor and loads no other abt module.
logger = logging.getLogger(__name__)

# ── event base ───────────────────────────────────────────────────────────────


class Event(msgspec.Struct, frozen=True, tag=True):
    """Base for all framework events. ``tag=True`` enables polymorphic decode."""

    timestamp: float = msgspec.field(default_factory=time.time)


# ── compile lifecycle ────────────────────────────────────────────────────────


class CompileStarted(Event, frozen=True):
    project_root: str = ""


class CompileFinished(Event, frozen=True):
    n_agents: int = 0
    elapsed_seconds: float = 0.0
    ok: bool = True


class CompileBanner(Event, frozen=True):
    """CLI-facing header line at the start of compile (version + project + target).

    One-shot, free-text. Subscribers can format it however they like (TTY
    rendering, JSON log line, metric). The framework never emits more than one
    banner per compile lifecycle.
    """

    message: str = ""


class CompileStep(Event, frozen=True):
    """Free-text progress line emitted during compile (one per phase boundary).

    CLI-facing UX strings only (``Manifest ready (N agents)``,
    ``Manifest cache hit…`` etc.).
    """

    message: str = ""


# ── cache events ─────────────────────────────────────────────────────────────


class CacheHit(Event, frozen=True):
    """Emitted when the partial-parse cache is valid and used.

    ``fingerprint_prefix`` is the first 32 hex characters of the compile
    fingerprint (SHA256 over source files + versions). Display it as
    ``fp=<prefix>…`` to let users correlate cache hits across runs.
    """

    fingerprint_prefix: str = ""


class CacheMiss(Event, frozen=True):
    reason: str = ""


# ── run lifecycle ────────────────────────────────────────────────────────────


class WorkflowPhaseBegin(Event, frozen=True):
    """Coordinator-only: a workflow dispatch phase started."""

    run_id: str = ""
    workflow_name: str = ""
    phase: str = ""
    turn_index: int = -1


class WorkflowPhaseEnd(Event, frozen=True):
    """Coordinator-only: a workflow dispatch phase finished."""

    run_id: str = ""
    workflow_name: str = ""
    phase: str = ""
    ok: bool = True
    duration_ms: float = 0.0
    turn_index: int = -1


class RunGuardrailTriggered(Event, frozen=True):
    """A run guardrail fired (timeout, budget, loop detection, approval pause)."""

    run_id: str = ""
    guardrail: str = ""
    agent_name: str = ""
    detail: str = ""


class AgentRunStarted(Event, frozen=True):
    run_id: str = ""
    agent_name: str = ""
    index: int = 0
    total: int = 0


class AgentRunFinished(Event, frozen=True):
    run_id: str = ""
    agent_name: str = ""
    ok: bool = True
    elapsed_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str = ""


# ── token / cost tracking ───────────────────────────────────────────────────


class TokenUsage(Event, frozen=True):
    run_id: str = ""
    agent_name: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


# ── diagnostics ──────────────────────────────────────────────────────────────


class Error(Event, frozen=True):
    run_id: str = ""
    message: str = ""
    exception_type: str = ""
    agent_name: str = ""


# ── event bus ────────────────────────────────────────────────────────────────

Unsubscribe = Callable[[], None]
EventHandler = Callable[[Event], None]


class EventBus:
    """Lightweight synchronous event bus. Non-blocking emit, ordered dispatch.

    Context-var-scoped: each test or async task can get its own bus via
    ``with event_bus_scope_cm(bus):``.
    """

    __slots__ = ("_emitting_error", "_handlers")

    def __init__(self) -> None:
        self._handlers: list[EventHandler] = []
        self._emitting_error: bool = False

    def emit(self, event: Event) -> None:
        """Dispatch *event* to all subscribers.

        Iterates a **snapshot** of the handler list so a handler that
        (un)subscribes during dispatch cannot skip or double-fire its peers.
        Handler exceptions are logged via ``logger.exception`` and re-surfaced
        as an :class:`Error` event on the bus itself. The re-entry guard
        (``_emitting_error``) prevents infinite loops if the Error handler also
        raises.
        """
        snapshot = tuple(self._handlers)
        for handler in snapshot:
            try:
                handler(event)
            except Exception as exc:
                logger.exception("EventBus handler %r raised on %s", handler, type(event).__name__)
                if not self._emitting_error:
                    self._emitting_error = True
                    try:
                        err = Error(
                            message=str(exc),
                            exception_type=type(exc).__name__,
                            run_id=getattr(event, "run_id", "") or "",
                            agent_name=getattr(event, "agent_name", "") or "",
                        )
                        # Snapshot again: handlers installed *since* this emit
                        # call started should still see the Error event.
                        for h in tuple(self._handlers):
                            if h is handler:
                                continue
                            try:
                                h(err)
                            except Exception:
                                logger.exception("EventBus error-handler %r raised on Error event", h)
                    finally:
                        self._emitting_error = False

    def subscribe(self, handler: EventHandler) -> Unsubscribe:
        """Register *handler*; returns a callable that removes it."""
        self._handlers.append(handler)

        def _unsub() -> None:
            try:
                self._handlers.remove(handler)
            except ValueError:
                pass

        return _unsub

    def subscribe_type(self, event_type: type[Event], handler: Callable[[Any], None]) -> Unsubscribe:
        """Subscribe to a specific event type only."""

        def _filter(event: Event) -> None:
            if isinstance(event, event_type):
                handler(event)

        return self.subscribe(_filter)

    def clear(self) -> None:
        """Remove all subscribers (useful in tests)."""
        self._handlers.clear()


# ── context-var scoping ──────────────────────────────────────────────────────

_current_bus: contextvars.ContextVar[EventBus] = contextvars.ContextVar("_current_bus")

# Process-wide default bus (used when no scoped bus is set).
_default_bus = EventBus()


def get_event_bus() -> EventBus:
    """Return the current context-scoped bus, or the process-wide default."""
    return _current_bus.get(_default_bus)


@contextlib.contextmanager
def event_bus_scope_cm(bus: EventBus) -> Iterator[EventBus]:
    """Context manager for scoping an :class:`EventBus` to a block.

    Usage::

        with event_bus_scope_cm(EventBus()) as bus:
            ...  # get_event_bus() returns `bus` inside this block
    """
    token = _current_bus.set(bus)
    try:
        yield bus
    finally:
        _current_bus.reset(token)


def emit(event: Event) -> None:
    """Convenience: emit on the current bus."""
    get_event_bus().emit(event)


__all__ = [
    "AgentRunFinished",
    "AgentRunStarted",
    "CacheHit",
    "CacheMiss",
    "CompileBanner",
    "CompileFinished",
    "CompileStarted",
    "CompileStep",
    "Error",
    "Event",
    "EventBus",
    "EventHandler",
    "RunGuardrailTriggered",
    "TokenUsage",
    "Unsubscribe",
    "WorkflowPhaseBegin",
    "WorkflowPhaseEnd",
    "emit",
    "event_bus_scope_cm",
    "get_event_bus",
]
