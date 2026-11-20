"""Steering contract — messages sent to a conversation while an agent run is in flight.

A producer (the ``abt docs serve`` chat API, a Slack watch trigger, a REPL) calls :func:`steer` with the
conversation's thread id. The run that owns that thread shows each message to every agent that is
running (or starts) while it is pending, at that agent's next model call, as a ``HumanMessage``.

Depends only on stdlib so it can be imported from any layer. The channel is bound on
:data:`current_steering_channel` by :func:`steering_scope` (the same ContextVar shape as
:data:`abt.contracts.confirmation.current_confirmation_gate`), so middleware resolves it at model-call
time without a direct dependency on the caller.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Protocol

logger = logging.getLogger(__name__)

#: ``additional_kwargs`` key on a ``HumanMessage`` that came from a steering channel rather than the
#: conversation's own turn input. Middleware that scans back to "this turn's input" skips these.
STEER_MARKER = "abt_steer"


@dataclass(frozen=True)
class SteeringMessage:
    """One message to deliver to a running agent."""

    text: str
    #: Called once, when the first agent reads the message. May run on any thread.
    on_delivered: Callable[[], None] | None = None
    #: Called if the run ends before the message reaches a model call, so the producer can deliver it
    #: another way (a follow-up run). Without it an undelivered message is dropped with a warning.
    on_undelivered: Callable[[], None] | None = None


def _notify(messages: list[SteeringMessage], hook: str) -> None:
    for message in messages:
        callback = getattr(message, hook)
        if callback is None:
            continue
        try:
            callback()
        except Exception:
            logger.exception("Steering %s callback failed", hook)


@dataclass
class _Entry:
    message: SteeringMessage
    seq: int
    #: Readers that took the message. Empty means nobody did, so it is still owed to whoever reads next.
    readers: set[str] = field(default_factory=set)


class SteeringChannel:
    """Thread-safe log between steering producers and the agents of one run.

    Every reader (an agent run, identified by a key) sees a message once. A message reaches the readers
    registered when it arrives, so agents running in parallel all see it. One that no reader took stays
    available to the next reader to ask, so a message sent while a node that cannot read it runs is not
    lost to the nodes after it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[_Entry] = []
        self._start: dict[str, int] = {}
        self._closed = False

    def put(self, message: SteeringMessage) -> bool:
        """Queue *message*; ``False`` when the run already ended, so the caller must deliver it itself."""
        with self._lock:
            if self._closed:
                return False
            self._entries.append(_Entry(message, len(self._entries)))
            return True

    def register(self, reader: str) -> None:
        """Count *reader* among the recipients of every message that arrives from now on."""
        with self._lock:
            self._start.setdefault(reader, len(self._entries))

    def _due(self, reader: str) -> list[_Entry]:
        start = self._start.setdefault(reader, len(self._entries))
        return [e for e in self._entries if reader not in e.readers and (e.seq >= start or not e.readers)]

    def has_pending(self, reader: str) -> bool:
        with self._lock:
            return bool(self._due(reader))

    def drain(self, reader: str) -> list[SteeringMessage]:
        """Return the messages *reader* has not seen, oldest first."""
        with self._lock:
            due = self._due(reader)
            first_reads = [e.message for e in due if not e.readers]
            for entry in due:
                entry.readers.add(reader)
        _notify(first_reads, "on_delivered")
        return [e.message for e in due]

    def close(self) -> list[SteeringMessage]:
        """Refuse further messages and return those no reader took."""
        with self._lock:
            self._closed = True
            return [e.message for e in self._entries if not e.readers]


#: Process-wide: producers live on other tasks than the run (an HTTP handler, a Slack event loop).
_ACTIVE: dict[str, SteeringChannel] = {}
_ACTIVE_LOCK = threading.Lock()


class SteeringRelay(Protocol):
    """Carries messages from other processes to the run that owns a thread (``abt watch produce``/``consume``)."""

    def open(self, thread_id: str) -> Callable[[], None]:
        """A run started on *thread_id*; the returned callable is called when it has ended."""
        ...


_relay: SteeringRelay | None = None


def set_steering_relay(relay: SteeringRelay | None) -> None:
    """Install the relay told about every run that opens a thread for steering, or remove it with ``None``."""
    global _relay
    _relay = relay


current_steering_channel: contextvars.ContextVar[SteeringChannel | None] = contextvars.ContextVar(
    "abt_current_steering_channel", default=None
)


def steer(thread_id: str, message: SteeringMessage) -> bool:
    """Hand *message* to the run in flight on *thread_id*; ``False`` when no run is accepting messages."""
    with _ACTIVE_LOCK:
        channel = _ACTIVE.get(thread_id)
    return channel is not None and channel.put(message)


def is_steerable(thread_id: str) -> bool:
    """Whether a run on *thread_id* is currently accepting steering messages."""
    with _ACTIVE_LOCK:
        return thread_id in _ACTIVE


def _redeliver(left: list[SteeringMessage]) -> None:
    for message in left:
        if message.on_undelivered is None:
            logger.warning("Steering message dropped: the run ended before it reached a model call")
    _notify(left, "on_undelivered")


def _open_relay(thread_id: str) -> Callable[[], None] | None:
    if _relay is None:
        return None
    try:
        return _relay.open(thread_id)
    except Exception:
        logger.exception("Steering relay failed to open")
        return None


@contextmanager
def steering_scope(thread_id: str | None) -> Iterator[SteeringChannel | None]:
    """Open *thread_id* for steering for the duration of one run.

    Nested scopes (a workflow's agent nodes run inside the workflow's scope) share the outermost
    channel and register their own thread id as a reader, so a message reaches every node that is
    running. ``None`` is yielded when there is nothing to open: no thread id, or another run already
    owns it.
    """
    outer = current_steering_channel.get()
    if outer is not None or not thread_id:
        if outer is not None and thread_id:
            outer.register(thread_id)
        yield outer
        return
    channel = SteeringChannel()
    channel.register(thread_id)
    with _ACTIVE_LOCK:
        if thread_id in _ACTIVE:
            owned = False
        else:
            _ACTIVE[thread_id] = channel
            owned = True
    if not owned:
        yield None
        return
    relay_closed = _open_relay(thread_id)
    token = current_steering_channel.set(channel)
    try:
        yield channel
    finally:
        current_steering_channel.reset(token)
        with _ACTIVE_LOCK:
            _ACTIVE.pop(thread_id, None)
        _redeliver(channel.close())
        if relay_closed is not None:
            try:
                relay_closed()
            except Exception:
                logger.exception("Steering relay failed to close")


__all__ = [
    "STEER_MARKER",
    "SteeringChannel",
    "SteeringMessage",
    "SteeringRelay",
    "current_steering_channel",
    "is_steerable",
    "set_steering_relay",
    "steer",
    "steering_scope",
]
