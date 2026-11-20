"""Unit tests for :class:`abt.contracts.events.EventBus` invariants.

Focuses on the guarantees that live subscribers rely on:

- Handlers iterated during a single ``emit()`` call are a **snapshot**: a
  handler that unsubscribes itself or a peer cannot skip / double-fire other
  subscribers within the same dispatch.
- Exceptions inside a handler are absorbed and re-surfaced as an ``Error``
  event on the bus, with the re-entry guard preventing infinite loops.
"""

from __future__ import annotations

from abt.contracts.events import (
    CompileFinished,
    Error,
    EventBus,
)


def test_emit_iterates_snapshot_so_mid_dispatch_unsubscribe_is_safe() -> None:
    """Unsubscribing a peer during dispatch must not skip its invocation."""
    bus = EventBus()
    calls: list[str] = []
    unsub_b: list = []

    def handler_a(e: object) -> None:
        del e
        calls.append("a")
        # Unsubscribe B *during* the dispatch of this event. With the snapshot
        # guarantee, B still runs exactly once for this event.
        if unsub_b:
            unsub_b.pop()()

    def handler_b(e: object) -> None:
        del e
        calls.append("b")

    def handler_c(e: object) -> None:
        del e
        calls.append("c")

    bus.subscribe(handler_a)
    unsub_b.append(bus.subscribe(handler_b))
    bus.subscribe(handler_c)

    bus.emit(CompileFinished())
    assert calls == ["a", "b", "c"], (
        f"Expected snapshot-style dispatch of a,b,c; got {calls}. "
        "A mid-dispatch unsubscribe must not skip the already-captured peers."
    )

    # Second emit: B is actually gone now.
    calls.clear()
    bus.emit(CompileFinished())
    assert calls == ["a", "c"]


def test_emit_subscribe_during_dispatch_does_not_fire_for_same_event() -> None:
    """A handler installed mid-dispatch only starts seeing *future* events."""
    bus = EventBus()
    seen: list[str] = []

    def late(e: object) -> None:
        del e
        seen.append("late")

    def installer(e: object) -> None:
        del e
        seen.append("installer")
        bus.subscribe(late)

    bus.subscribe(installer)
    bus.emit(CompileFinished())
    assert seen == ["installer"], f"late handler leaked into its own installing emit: {seen}"

    seen.clear()
    bus.emit(CompileFinished())
    assert seen == ["installer", "late"]


def test_handler_exception_is_reemitted_as_error_event() -> None:
    """A raising handler yields an Error event on the same bus."""
    bus = EventBus()
    errors: list[Error] = []

    def bad(e: object) -> None:
        del e
        raise RuntimeError("boom")

    bus.subscribe(bad)
    bus.subscribe_type(Error, errors.append)
    bus.emit(CompileFinished(n_agents=1))

    assert len(errors) == 1
    assert errors[0].exception_type == "RuntimeError"
    assert "boom" in errors[0].message


def test_error_reentry_guard_prevents_infinite_loop() -> None:
    """If the Error handler also raises, emit() must terminate (no recursion)."""
    bus = EventBus()

    def bad(e: object) -> None:
        del e
        raise RuntimeError("first")

    def also_bad(e: object) -> None:
        # This fires for the *Error* event re-emitted by the first failure.
        # With the re-entry guard it must not trigger another Error cascade.
        if isinstance(e, Error):
            raise ValueError("second")

    bus.subscribe(bad)
    bus.subscribe(also_bad)
    bus.emit(CompileFinished(n_agents=0))  # Should return normally.
