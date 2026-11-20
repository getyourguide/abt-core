"""In-process metrics counters with optional OTLP export (lazy)."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field

from abt.infra.observability.config import is_observability_enabled
from abt.log import get_logger

logger = get_logger(__name__)

_lock = threading.Lock()
_counters: dict[str, int] = {}
_histograms: dict[str, list[float]] = {}


def _inc(name: str, *, delta: int = 1) -> None:
    if not is_observability_enabled():
        return
    with _lock:
        _counters[name] = _counters.get(name, 0) + delta
    _maybe_export_counter(name, delta)


def _record_duration(name: str, seconds: float) -> None:
    if not is_observability_enabled():
        return
    with _lock:
        bucket = _histograms.setdefault(name, [])
        bucket.append(seconds)
        if len(bucket) > 256:
            del bucket[:128]
    _maybe_export_histogram(name, seconds)


def record_compile_phase(phase: str, elapsed_seconds: float) -> None:
    _inc(f"abt.compile.phase.{phase}")
    _record_duration("abt.compile.phase_seconds", elapsed_seconds)


def record_compile_finished(*, n_agents: int, elapsed_seconds: float) -> None:
    _inc("abt.compile.finished")
    _record_duration("abt.compile.total_seconds", elapsed_seconds)
    logger.debug(
        "observability compile_finished n_agents=%d elapsed=%.3fs",
        n_agents,
        elapsed_seconds,
    )


def record_agent_stream(
    *,
    ok: bool,
    elapsed_seconds: float,
    input_tokens: int,
    output_tokens: int,
) -> None:
    _inc("abt.run.agent.finished")
    if not ok:
        _inc("abt.run.agent.failed")
    _record_duration("abt.run.agent_seconds", elapsed_seconds)
    if input_tokens:
        _inc("abt.run.tokens.input", delta=input_tokens)
    if output_tokens:
        _inc("abt.run.tokens.output", delta=output_tokens)


def record_mcp_cache(*, source: str, hit: bool) -> None:
    if hit:
        _inc("abt.mcp.cache.hit")
        _inc(f"abt.mcp.cache.hit.{source}")
    else:
        _inc("abt.mcp.cache.miss")
        _inc(f"abt.mcp.cache.miss.{source}")


def record_mcp_load(*, source: str, elapsed_seconds: float, tool_count: int) -> None:
    _inc("abt.mcp.load")
    _record_duration("abt.mcp.load_seconds", elapsed_seconds)
    logger.debug(
        "observability mcp_load source=%s tools=%d elapsed=%.3fs",
        source,
        tool_count,
        elapsed_seconds,
    )


def record_model_rate_limit_wait(seconds: float) -> None:
    """A model call that waited for a fleet rate-limit slot, and for how long."""
    _inc("abt.model.rate_limit.waited")
    _record_duration("abt.model.rate_limit.wait_seconds", seconds)


def record_partial_parse_cache(*, hit: bool) -> None:
    _inc("abt.compile.cache.hit" if hit else "abt.compile.cache.miss")


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    counters: Mapping[str, int] = field(default_factory=dict)
    histograms: Mapping[str, tuple[float, ...]] = field(default_factory=dict)


def snapshot_metrics() -> MetricsSnapshot:
    """Return a point-in-time copy of in-process counters (for tests and debug)."""
    with _lock:
        return MetricsSnapshot(
            counters=dict(_counters),
            histograms={k: tuple(v) for k, v in _histograms.items()},
        )


def reset_metrics_for_tests() -> None:
    with _lock:
        _counters.clear()
        _histograms.clear()


def _maybe_export_counter(name: str, delta: int) -> None:
    from abt.infra.observability.otel import export_counter

    export_counter(name, delta)


def _maybe_export_histogram(name: str, value: float) -> None:
    from abt.infra.observability.otel import export_histogram

    export_histogram(name, value)


__all__ = [
    "MetricsSnapshot",
    "record_agent_stream",
    "record_compile_finished",
    "record_compile_phase",
    "record_mcp_cache",
    "record_mcp_load",
    "record_model_rate_limit_wait",
    "record_partial_parse_cache",
    "reset_metrics_for_tests",
    "snapshot_metrics",
]
