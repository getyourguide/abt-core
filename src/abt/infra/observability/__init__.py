"""Optional observability layer (metrics, EventBus bridge, OTLP export).

Enable with ``ABT_OBSERVABILITY=1`` or ``OTEL_EXPORTER_OTLP_ENDPOINT``. Install
``abt-core[observability]`` for OpenTelemetry exporters. Heavy dependencies are
never imported unless observability is active.
"""

from abt.infra.observability.config import (
    ABT_OBSERVABILITY_ENV,
    OTEL_ENDPOINT_ENV,
    OTEL_SERVICE_NAME_ENV,
    is_observability_enabled,
    otel_service_name,
)
from abt.infra.observability.event_bridge import install_event_bridge, observability_scope, uninstall_event_bridge
from abt.infra.observability.metrics import MetricsSnapshot, reset_metrics_for_tests, snapshot_metrics

_LAZY_HOOK_EXPORTS = {
    "begin_agent_stream_observability",
    "emit_run_guardrail_triggered",
    "ensure_stream_callbacks",
    "finalize_agent_stream_observability",
    "observe_compile_phase",
    "observe_workflow_phase",
    "record_mcp_cache_event",
    "run_compile_phase",
}


def __getattr__(name: str):
    if name in _LAZY_HOOK_EXPORTS:
        from abt.infra.observability import hooks

        return getattr(hooks, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ABT_OBSERVABILITY_ENV",
    "OTEL_ENDPOINT_ENV",
    "OTEL_SERVICE_NAME_ENV",
    "MetricsSnapshot",
    "begin_agent_stream_observability",
    "emit_run_guardrail_triggered",
    "ensure_stream_callbacks",
    "finalize_agent_stream_observability",
    "install_event_bridge",
    "is_observability_enabled",
    "observability_scope",
    "observe_compile_phase",
    "observe_workflow_phase",
    "otel_service_name",
    "record_mcp_cache_event",
    "reset_metrics_for_tests",
    "run_compile_phase",
    "snapshot_metrics",
    "uninstall_event_bridge",
]
