"""Lazy OpenTelemetry setup — only loads when the observability extra is installed."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from abt.infra.observability.config import is_otel_export_enabled, otel_service_name
from abt.log import get_logger

logger = get_logger(__name__)


@dataclass
class _OtelState:
    tracer: Any | None = None
    meter: Any | None = None
    counter_cache: dict[str, Any] = field(default_factory=dict)
    histogram_cache: dict[str, Any] = field(default_factory=dict)
    init_attempted: bool = False
    available: bool = False


_state = _OtelState()
_init_lock = threading.Lock()
_instrument_lock = threading.Lock()


def reset_otel_for_tests() -> None:
    """Clear OTEL singleton state (unit tests only)."""
    _state.tracer = None
    _state.meter = None
    _state.counter_cache.clear()
    _state.histogram_cache.clear()
    _state.init_attempted = False
    _state.available = False


def _ensure_otel() -> bool:
    if _state.init_attempted:
        return _state.available
    with _init_lock:
        if _state.init_attempted:
            return _state.available
        if not is_otel_export_enabled():
            return False
        _state.init_attempted = True
        try:
            from opentelemetry import metrics, trace
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError:
            logger.debug("observability extra not installed; OTLP export disabled")
            return False

        resource = Resource.create({"service.name": otel_service_name()})
        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(tracer_provider)
        reader = PeriodicExportingMetricReader(OTLPMetricExporter())
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
        _state.tracer = trace.get_tracer("abt-core")
        _state.meter = metrics.get_meter("abt-core")
        _state.available = True
        logger.info("OpenTelemetry OTLP export enabled for service=%s", otel_service_name())
        return True


@contextlib.contextmanager
def start_span(name: str, *, attributes: Mapping[str, str | int | float | bool] | None = None) -> Iterator[Any]:
    """Context manager yielding an OTEL span, or a no-op when disabled."""
    if not _ensure_otel() or _state.tracer is None:
        yield None
        return
    with _state.tracer.start_as_current_span(name) as span:
        if attributes:
            for key, value in attributes.items():
                span.set_attribute(key, value)
        yield span


def start_manual_span(
    name: str,
    *,
    attributes: Mapping[str, str | int | float | bool] | None = None,
) -> Any | None:
    """Start a span that must be ended explicitly (for async LangChain callbacks)."""
    if not _ensure_otel() or _state.tracer is None:
        return None
    span = _state.tracer.start_span(name)
    if attributes:
        for key, value in attributes.items():
            span.set_attribute(key, value)
    return span


def _get_counter(name: str) -> Any:
    with _instrument_lock:
        counter = _state.counter_cache.get(name)
        if counter is None:
            if _state.meter is None:
                raise RuntimeError("OTEL meter unavailable")
            counter = _state.meter.create_counter(name)
            _state.counter_cache[name] = counter
        return counter


def _get_histogram(name: str) -> Any:
    with _instrument_lock:
        histogram = _state.histogram_cache.get(name)
        if histogram is None:
            if _state.meter is None:
                raise RuntimeError("OTEL meter unavailable")
            histogram = _state.meter.create_histogram(name)
            _state.histogram_cache[name] = histogram
        return histogram


def export_counter(name: str, delta: int) -> None:
    if not _ensure_otel() or _state.meter is None:
        return
    _get_counter(name).add(delta)


def export_histogram(name: str, value: float) -> None:
    if not _ensure_otel() or _state.meter is None:
        return
    _get_histogram(name).record(value)
