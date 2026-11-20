"""Bridge :class:`~abt.contracts.events.EventBus` events to metrics and OTLP."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import msgspec

from abt.contracts.events import (
    AgentRunFinished,
    AgentRunStarted,
    CacheHit,
    CacheMiss,
    CompileFinished,
    CompileStarted,
    CompileStep,
    Event,
    RunGuardrailTriggered,
    TokenUsage,
    WorkflowPhaseBegin,
    WorkflowPhaseEnd,
    get_event_bus,
)
from abt.infra.observability.config import is_observability_enabled
from abt.infra.observability.metrics import (
    record_compile_finished,
    record_partial_parse_cache,
)
from abt.log import get_logger

logger = get_logger(__name__)

# Events with no side effect beyond a debug log line — rendered generically
# from their own fields instead of one bespoke logger.debug(...) call each.
_LOG_ONLY_EVENT_TYPES = (
    CompileStep,
    AgentRunStarted,
    AgentRunFinished,
    TokenUsage,
    WorkflowPhaseBegin,
    WorkflowPhaseEnd,
    RunGuardrailTriggered,
)


@dataclass
class _BridgeState:
    installed: bool = False
    unsubscribe: Any | None = None
    compile_started_at: float | None = None


_state = _BridgeState()


def _handle_event(event: Event) -> None:
    if isinstance(event, CompileStarted):
        _state.compile_started_at = time.monotonic()
        logger.debug("observability compile_started root=%s", event.project_root)
    elif isinstance(event, CompileFinished):
        elapsed = 0.0 if _state.compile_started_at is None else max(0.0, time.monotonic() - _state.compile_started_at)
        record_compile_finished(n_agents=event.n_agents, elapsed_seconds=elapsed)
        _state.compile_started_at = None
        logger.debug(
            "observability compile_finished n_agents=%d elapsed=%.3fs",
            event.n_agents,
            elapsed,
        )
    elif isinstance(event, CacheHit):
        record_partial_parse_cache(hit=True)
    elif isinstance(event, CacheMiss):
        record_partial_parse_cache(hit=False)
    elif isinstance(event, _LOG_ONLY_EVENT_TYPES):
        logger.debug("observability %s %s", type(event).__name__, msgspec.structs.asdict(event))


def install_event_bridge() -> None:
    """Subscribe once to the process-wide EventBus when observability is enabled."""
    if _state.installed or not is_observability_enabled():
        return
    bus = get_event_bus()
    _state.unsubscribe = bus.subscribe(_handle_event)
    _state.installed = True
    logger.debug("observability event bridge installed")


def uninstall_event_bridge() -> None:
    if _state.unsubscribe is not None:
        _state.unsubscribe()
        _state.unsubscribe = None
    _state.installed = False
    _state.compile_started_at = None


@contextmanager
def observability_scope() -> Iterator[None]:
    """Install the event bridge for a CLI/SDK scope and tear it down on exit."""
    install_event_bridge()
    try:
        yield
    finally:
        uninstall_event_bridge()
