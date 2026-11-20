"""Observability activation — env-only checks with zero heavy imports."""

from __future__ import annotations

import os

OTEL_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
ABT_OBSERVABILITY_ENV = "ABT_OBSERVABILITY"
OTEL_SERVICE_NAME_ENV = "OTEL_SERVICE_NAME"
BRAINTRUST_API_KEY_ENV = "BRAINTRUST_API_KEY"
BRAINTRUST_PROJECT_ENV = "BRAINTRUST_PROJECT"


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def is_observability_enabled() -> bool:
    """Return True when observability hooks should run (metrics, events, optional OTLP)."""
    if _truthy(os.environ.get(ABT_OBSERVABILITY_ENV)):
        return True
    return is_otel_export_enabled()


def is_otel_export_enabled() -> bool:
    """Return True when OTLP exporters should initialize (requires observability extra)."""
    return bool((os.environ.get(OTEL_ENDPOINT_ENV) or "").strip())


def otel_service_name() -> str:
    return (os.environ.get(OTEL_SERVICE_NAME_ENV) or "abt-core").strip() or "abt-core"


def is_braintrust_enabled() -> bool:
    """Return True when Braintrust LangChain tracing should attach to agent streams."""
    return bool((os.environ.get(BRAINTRUST_API_KEY_ENV) or "").strip())


def braintrust_project() -> str:
    return (os.environ.get(BRAINTRUST_PROJECT_ENV) or "abt-core").strip() or "abt-core"
