"""Unit tests for the optional observability layer."""

from __future__ import annotations

import asyncio
import builtins
import contextvars
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from abt.contracts.events import (
    AgentRunFinished,
    CompileStep,
    EventBus,
    TokenUsage,
    event_bus_scope_cm,
)
from abt.core.components.stream_processor import run_agent_stream
from abt.infra.llm.logging_callback import TokenAuditCallback
from abt.infra.observability import (
    begin_agent_stream_observability,
    ensure_stream_callbacks,
    finalize_agent_stream_observability,
    is_observability_enabled,
    observe_compile_phase,
    otel_service_name,
    record_mcp_cache_event,
    reset_metrics_for_tests,
    run_compile_phase,
    snapshot_metrics,
)
from abt.infra.observability.braintrust_callbacks import (
    braintrust_workflow_span_scope,
    get_braintrust_callback,
    reset_braintrust_for_tests,
)
from abt.infra.observability.config import braintrust_project, is_braintrust_enabled, is_otel_export_enabled
from abt.infra.observability.event_bridge import install_event_bridge, uninstall_event_bridge
from abt.infra.observability.hooks import record_mcp_load_event
from abt.infra.observability.metrics import record_agent_stream
from abt.infra.observability.otel import reset_otel_for_tests
from abt.output.sink import NullRunOutputSink


def _track_otel_providers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record the providers abt hands to OpenTelemetry's global setters (nothing with the SDK absent)."""
    providers: list[Any] = []
    if not _installed("opentelemetry.sdk"):
        return providers
    from opentelemetry import metrics, trace

    def recording(real: Any) -> Any:
        def record(provider: Any) -> None:
            providers.append(provider)
            real(provider)

        return record

    for module, setter in ((trace, "set_tracer_provider"), (metrics, "set_meter_provider")):
        monkeypatch.setattr(module, setter, recording(getattr(module, setter)))
    return providers


@pytest.fixture(autouse=True)
def _reset_observability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_OBSERVABILITY", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("BRAINTRUST_API_KEY", raising=False)
    monkeypatch.delenv("BRAINTRUST_PROJECT", raising=False)
    reset_metrics_for_tests()
    reset_otel_for_tests()
    reset_braintrust_for_tests()
    uninstall_event_bridge()
    providers = _track_otel_providers(monkeypatch)
    yield
    # OpenTelemetry keeps the first global provider for the whole process, so a later test's own exporters are
    # never registered. Each one still starts a thread that retries a dead endpoint and logs into whichever
    # test runs next (e.g. as the first record of a later ``caplog``), so every provider a test built is stopped.
    # A test that asserts on exported spans or metrics installs fake OpenTelemetry modules instead
    # (``_install_fake_otel_modules``), since the real global provider is stopped by then.
    for provider in providers:
        provider.shutdown()
    uninstall_event_bridge()
    reset_braintrust_for_tests()
    reset_otel_for_tests()
    reset_metrics_for_tests()


def test_observability_disabled_by_default() -> None:
    assert is_observability_enabled() is False
    snap = snapshot_metrics()
    record_mcp_cache_event(source="github", hit=True)
    assert snap.counters == snapshot_metrics().counters


def test_observability_enabled_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    assert is_observability_enabled() is True
    record_mcp_cache_event(source="github", hit=False)
    snap = snapshot_metrics()
    assert snap.counters.get("abt.mcp.cache.miss") == 1


def test_compile_phase_emits_step_and_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    events: list[str] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(CompileStep, lambda e: events.append(e.message))
        with observe_compile_phase("discovery"):
            pass
    assert events[0] == "discovery:start"
    assert events[1].startswith("discovery:done")
    assert snapshot_metrics().counters.get("abt.compile.phase.discovery") == 1


def test_finalize_agent_stream_emits_run_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    finished: list[AgentRunFinished] = []
    tokens: list[TokenUsage] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(AgentRunFinished, finished.append)
        bus.subscribe_type(TokenUsage, tokens.append)
        finalize_agent_stream_observability(
            run_id="rid-1",
            agent_name="agent-a",
            started_at=0.0,
            ok=True,
            input_tokens=10,
            output_tokens=5,
        )
    assert finished[0].run_id == "rid-1"
    assert finished[0].input_tokens == 10
    assert tokens[0].output_tokens == 5


def test_event_bridge_records_compile_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.contracts.events import CompileFinished, CompileStarted, emit

    install_event_bridge()
    emit(CompileStarted(project_root="/tmp/project"))
    emit(CompileFinished(n_agents=3, elapsed_seconds=0.5))
    snap = snapshot_metrics()
    assert snap.counters.get("abt.compile.finished") == 1


def test_ensure_stream_callbacks_appends_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.infra.llm.logging_callback import TokenAuditCallback

    callbacks = ensure_stream_callbacks([TokenAuditCallback()], run_id="r1", agent_name="a1")
    assert len(callbacks) == 2


def test_record_mcp_load_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    record_mcp_load_event(source="github", elapsed_seconds=0.5, tool_count=3)
    snap = snapshot_metrics()
    assert snap.counters.get("abt.mcp.load") == 1


def test_event_bridge_records_partial_parse_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.contracts.events import CacheHit, CacheMiss, emit

    install_event_bridge()
    emit(CacheHit(fingerprint_prefix="abc"))
    emit(CacheMiss(reason="stale"))
    snap = snapshot_metrics()
    assert snap.counters.get("abt.compile.cache.hit") == 1
    assert snap.counters.get("abt.compile.cache.miss") == 1


def test_observability_callback_tool_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    from uuid import uuid4

    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    spans: list[tuple[str, dict[str, str] | None]] = []

    class _FakeSpan:
        def end(self) -> None:
            return None

    def _fake_start(name: str, *, attributes: dict[str, str] | None = None) -> _FakeSpan:
        spans.append((name, attributes))
        return _FakeSpan()

    monkeypatch.setattr(
        "abt.infra.observability.langchain_callbacks.start_manual_span",
        _fake_start,
    )
    from abt.infra.observability.langchain_callbacks import ObservabilityCallback

    cb = ObservabilityCallback(run_id="run-1", agent_name="agent-a")
    run_id = uuid4()
    cb.on_tool_start({"name": "search_code"}, "query", run_id=run_id)
    cb.on_tool_end("ok", run_id=run_id)
    cb.on_tool_error(RuntimeError("boom"), run_id=uuid4())

    assert spans[0][0] == "abt.tool.call"
    assert spans[0][1] is not None
    assert spans[0][1]["tool.name"] == "search_code"


def test_otel_export_noops_without_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    reset_otel_for_tests()
    from abt.infra.observability import otel as otel_mod

    otel_mod.export_counter("abt.test.counter", 1)
    otel_mod.export_histogram("abt.test.hist", 0.1)
    with otel_mod.start_span("abt.test.span"):
        pass


def _installed(module: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:  # a parent package is absent
        return False


def test_otel_skips_init_until_endpoint_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    reset_otel_for_tests()
    from abt.infra.observability import otel as otel_mod

    assert otel_mod._ensure_otel() is False
    assert otel_mod._state.init_attempted is False
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    result = otel_mod._ensure_otel()
    assert otel_mod._state.init_attempted is True
    # `opentelemetry-api` alone is not enough (`mcp` pulls it in for everyone): init needs the SDK and exporter.
    has_extra = _installed("opentelemetry.sdk") and _installed("opentelemetry.exporter.otlp.proto.http")
    assert result is has_extra
    assert otel_mod._state.available is has_extra
    reset_otel_for_tests()


def test_event_bridge_clears_compile_timer_on_uninstall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.contracts.events import CompileFinished, CompileStarted, emit
    from abt.infra.observability import event_bridge as bridge_mod

    install_event_bridge()
    emit(CompileStarted(project_root="/tmp/project"))
    assert bridge_mod._state.compile_started_at is not None
    uninstall_event_bridge()
    assert bridge_mod._state.compile_started_at is None
    emit(CompileFinished(n_agents=1, elapsed_seconds=0.1))
    assert snapshot_metrics().counters.get("abt.compile.finished") is None


def test_observe_workflow_phase_emits_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.contracts.events import WorkflowPhaseBegin, WorkflowPhaseEnd
    from abt.infra.observability.hooks import observe_workflow_phase

    begins: list[WorkflowPhaseBegin] = []
    ends: list[WorkflowPhaseEnd] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(WorkflowPhaseBegin, begins.append)
        bus.subscribe_type(WorkflowPhaseEnd, ends.append)
        with observe_workflow_phase("compose_sources", workflow_name="wire_smoke", run_id="dispatch_wire_abc12345"):
            pass
    assert begins[0].phase == "compose_sources"
    assert begins[0].run_id == "dispatch_wire_abc12345"
    assert ends[0].ok is True
    assert ends[0].duration_ms >= 0


def test_emit_run_guardrail_triggered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.contracts.events import RunGuardrailTriggered
    from abt.infra.observability.hooks import emit_run_guardrail_triggered

    events: list[RunGuardrailTriggered] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(RunGuardrailTriggered, events.append)
        emit_run_guardrail_triggered(
            guardrail="budget_exhausted",
            agent_name="model-leaf",
            run_id="run_model-leaf_abc12345",
        )
    assert events[0].guardrail == "budget_exhausted"
    assert events[0].agent_name == "model-leaf"


def test_report_guardrail_triggered_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    from abt.core.orchestrator.guardrails import report_guardrail_triggered

    with caplog.at_level("WARNING"):
        report_guardrail_triggered(guardrail="timeout", agent_name="model-leaf", run_id="run_x")
    assert any("[GUARDRAIL] timeout" in rec.message and "run_id=run_x" in rec.message for rec in caplog.records)


def test_report_guardrail_triggered_logs_workspace_id_when_distinct(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from abt.core.orchestrator.guardrails import report_guardrail_triggered
    from abt.infra.run_identity import run_id_context_scope

    with caplog.at_level("WARNING"):
        with run_id_context_scope("dispatch_wire_abc12345"):
            report_guardrail_triggered(
                guardrail="timeout",
                agent_name="model-leaf",
                run_id="dispatch_wire_abc12345_t2_model-leaf",
            )
    assert any(
        "run_id=dispatch_wire_abc12345" in rec.message
        and "workspace_run_id=dispatch_wire_abc12345_t2_model-leaf" in rec.message
        for rec in caplog.records
    )


def test_stream_observability_prefers_context_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.contracts.events import AgentRunStarted
    from abt.infra.observability.hooks import begin_agent_stream_observability
    from abt.infra.run_identity import run_id_context_scope

    started: list[AgentRunStarted] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(AgentRunStarted, started.append)
        with run_id_context_scope("dispatch_wire_abc12345"):
            begin_agent_stream_observability(
                run_id="dispatch_wire_abc12345_t1_model-leaf",
                agent_name="model-leaf",
            )
    assert started[0].run_id == "dispatch_wire_abc12345"


def test_run_result_json_includes_guardrails_from_warning() -> None:
    from abt.contracts.types import RunResult
    from abt.core.components.artifact_writer import run_result_to_jsonable

    payload = run_result_to_jsonable(RunResult(ok=True, text="ok", warning="timeout"))
    assert payload["guardrails"]["middleware_warning"] == "timeout"


def test_braintrust_disabled_without_api_key() -> None:
    from abt.infra.observability.braintrust_callbacks import get_braintrust_callback
    from abt.infra.observability.config import is_braintrust_enabled

    assert is_braintrust_enabled() is False
    assert get_braintrust_callback() is None


def test_ensure_stream_callbacks_appends_braintrust_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")

    class _FakeHandler:
        pass

    monkeypatch.setattr(
        "abt.infra.observability.braintrust_callbacks.get_braintrust_callback",
        lambda: _FakeHandler(),
    )
    callbacks = ensure_stream_callbacks([], run_id="r1", agent_name="a1")
    assert len(callbacks) == 1
    assert isinstance(callbacks[0], _FakeHandler)


class _FakeSpan:
    def __init__(self, name: str) -> None:
        self.name = name

    def __enter__(self) -> _FakeSpan:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


def _install_fake_braintrust(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Patch ``sys.modules`` so ``import braintrust`` returns a fake with a spy ``start_span``."""
    fake_handler_cls = MagicMock()
    fake_bt = SimpleNamespace(
        init_logger=MagicMock(),
        start_span=MagicMock(side_effect=lambda name, tags=None: _FakeSpan(name)),
    )
    fake_langchain = SimpleNamespace(BraintrustCallbackHandler=fake_handler_cls)
    fake_bt.mcp_integration = MagicMock()
    fake_integrations = SimpleNamespace(MCPIntegration=fake_bt.mcp_integration)
    monkeypatch.setitem(sys.modules, "braintrust", fake_bt)
    monkeypatch.setitem(sys.modules, "braintrust.integrations", fake_integrations)
    monkeypatch.setitem(sys.modules, "braintrust.integrations.langchain", fake_langchain)
    return fake_bt


def test_workflow_span_scope_noop_when_braintrust_disabled() -> None:
    entered = False
    with braintrust_workflow_span_scope("my-workflow"):
        entered = True
    assert entered
    assert get_braintrust_callback() is None


def test_workflow_span_scope_noop_when_package_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    monkeypatch.delitem(sys.modules, "braintrust", raising=False)
    monkeypatch.delitem(sys.modules, "braintrust.integrations.langchain", raising=False)
    import builtins

    original_import = builtins.__import__

    def fail_braintrust(
        name: str, globals: object = None, locals: object = None, fromlist: tuple[str, ...] = (), level: int = 0
    ):
        if name == "braintrust":
            raise ImportError("braintrust not installed")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_braintrust)

    entered = False
    with braintrust_workflow_span_scope("my-workflow"):
        entered = True
    assert entered


def test_workflow_span_scope_forwards_tags_to_start_span(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)

    with braintrust_workflow_span_scope("refund-flow", tags=["finance", "tier-1"]):
        pass

    fake_bt.start_span.assert_called_once_with(name="refund-flow", tags=["finance", "tier-1"])


def test_braintrust_traces_mcp_client_calls_once_without_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)

    get_braintrust_callback()
    get_braintrust_callback()

    fake_bt.mcp_integration.setup.assert_called_once_with(client=True, server=False, capture_content=False)


@pytest.mark.parametrize("failure", [RuntimeError("patch failed"), False])
def test_braintrust_mcp_tracing_failure_keeps_langchain_tracing(
    monkeypatch: pytest.MonkeyPatch, failure: RuntimeError | bool
) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)
    if isinstance(failure, BaseException):
        fake_bt.mcp_integration.setup.side_effect = failure
    else:
        fake_bt.mcp_integration.setup.return_value = failure

    assert get_braintrust_callback() is not None
    get_braintrust_callback()

    fake_bt.init_logger.assert_called_once_with(project="abt-core")
    fake_bt.mcp_integration.setup.assert_called_once()


def test_workflow_span_scope_tags_default_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)

    with braintrust_workflow_span_scope("refund-flow"):
        pass

    fake_bt.start_span.assert_called_once_with(name="refund-flow", tags=None)


def test_get_braintrust_callback_has_no_parent_outside_workflow_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)
    handler_cls = fake_bt._handler_cls_ref = sys.modules["braintrust.integrations.langchain"].BraintrustCallbackHandler

    get_braintrust_callback()

    handler_cls.assert_called_once_with()


def test_get_braintrust_callback_parents_to_active_workflow_span(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)
    handler_cls = sys.modules["braintrust.integrations.langchain"].BraintrustCallbackHandler

    with braintrust_workflow_span_scope("refund-flow"):
        fake_bt.start_span.assert_called_once_with(name="refund-flow", tags=None)
        get_braintrust_callback()

    handler_cls.assert_called_once()
    _args, kwargs = handler_cls.call_args
    assert isinstance(kwargs["logger"], _FakeSpan)
    assert kwargs["logger"].name == "refund-flow"

    # Outside the scope again: no parent.
    handler_cls.reset_mock()
    get_braintrust_callback()
    handler_cls.assert_called_once_with()


def test_get_braintrust_callback_falls_back_when_handler_rejects_logger_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older/newer installed ``braintrust`` whose handler doesn't accept ``logger=``

    must not break tracing outright — fall back to unparented construction instead of
    raising, and stop retrying the ``logger=`` kwarg for the rest of the process.
    """
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_bt = _install_fake_braintrust(monkeypatch)
    handler_cls = sys.modules["braintrust.integrations.langchain"].BraintrustCallbackHandler

    def _reject_logger_kwarg(*args: object, **kwargs: object) -> MagicMock:
        if "logger" in kwargs:
            raise TypeError("BraintrustCallbackHandler() got an unexpected keyword argument 'logger'")
        return MagicMock()

    handler_cls.side_effect = _reject_logger_kwarg

    with braintrust_workflow_span_scope("refund-flow"):
        fake_bt.start_span.assert_called_once_with(name="refund-flow", tags=None)
        result = get_braintrust_callback()
        assert result is not None

        # Second call in the same scope must not retry the rejected kwarg.
        handler_cls.reset_mock(side_effect=True)
        get_braintrust_callback()
        handler_cls.assert_called_once_with()


@pytest.mark.asyncio
async def test_workflow_span_propagates_into_concurrent_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    _install_fake_braintrust(monkeypatch)
    handler_cls = sys.modules["braintrust.integrations.langchain"].BraintrustCallbackHandler

    async def child() -> None:
        get_braintrust_callback()

    with braintrust_workflow_span_scope("refund-flow"):
        async with asyncio.TaskGroup() as tg:
            for _ in range(3):
                tg.create_task(child(), context=contextvars.copy_context())

    assert handler_cls.call_count == 3
    assert all(c.kwargs["logger"].name == "refund-flow" for c in handler_cls.call_args_list)


def _install_fake_otel_modules(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    fake_tracer = MagicMock()
    fake_span = MagicMock()
    fake_span_cm = MagicMock()
    fake_span_cm.__enter__ = MagicMock(return_value=fake_span)
    fake_span_cm.__exit__ = MagicMock(return_value=False)
    fake_tracer.start_as_current_span.return_value = fake_span_cm
    fake_tracer.start_span.return_value = fake_span
    fake_counter = MagicMock()
    fake_histogram = MagicMock()
    fake_meter = MagicMock()
    fake_meter.create_counter.return_value = fake_counter
    fake_meter.create_histogram.return_value = fake_histogram
    fake_trace_mod = MagicMock()
    fake_trace_mod.get_tracer.return_value = fake_tracer
    fake_trace_mod.set_tracer_provider = MagicMock()
    fake_metrics_mod = MagicMock()
    fake_metrics_mod.get_meter.return_value = fake_meter
    fake_metrics_mod.set_meter_provider = MagicMock()

    class _FakeExporter:
        pass

    class _FakeBatchSpanProcessor:
        def __init__(self, _exporter: object) -> None:
            pass

    class _FakePeriodicReader:
        def __init__(self, _exporter: object) -> None:
            pass

    class _FakeTracerProvider:
        def __init__(self, resource: object | None = None) -> None:
            self.resource = resource

        def add_span_processor(self, _processor: object) -> None:
            return None

    class _FakeMeterProvider:
        def __init__(self, *, resource: object, metric_readers: list[object]) -> None:
            pass

    otel_root = SimpleNamespace(trace=fake_trace_mod, metrics=fake_metrics_mod)
    modules: dict[str, object] = {
        "opentelemetry": otel_root,
        "opentelemetry.exporter.otlp.proto.http.metric_exporter": SimpleNamespace(OTLPMetricExporter=_FakeExporter),
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": SimpleNamespace(OTLPSpanExporter=_FakeExporter),
        "opentelemetry.sdk.metrics": SimpleNamespace(MeterProvider=_FakeMeterProvider),
        "opentelemetry.sdk.metrics.export": SimpleNamespace(PeriodicExportingMetricReader=_FakePeriodicReader),
        "opentelemetry.sdk.resources": SimpleNamespace(Resource=SimpleNamespace(create=MagicMock(return_value={}))),
        "opentelemetry.sdk.trace": SimpleNamespace(TracerProvider=_FakeTracerProvider),
        "opentelemetry.sdk.trace.export": SimpleNamespace(BatchSpanProcessor=_FakeBatchSpanProcessor),
    }
    original_import = builtins.__import__

    def custom_import(
        name: str, globals: object = None, locals: object = None, fromlist: tuple[str, ...] = (), level: int = 0
    ):
        if name in modules:
            return modules[name]
        if name.startswith("opentelemetry"):
            return MagicMock()
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", custom_import)
    return fake_counter, fake_histogram


def test_observability_config_reads_env_and_counts_failed_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    assert is_otel_export_enabled() is True
    monkeypatch.setenv("OTEL_SERVICE_NAME", "custom-abt")
    assert otel_service_name() == "custom-abt"
    monkeypatch.setenv("BRAINTRUST_API_KEY", "bt-key")
    monkeypatch.setenv("BRAINTRUST_PROJECT", "my-project")
    assert is_braintrust_enabled() is True
    assert braintrust_project() == "my-project"

    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    begin_agent_stream_observability(run_id="run-1", agent_name="agent-a", agent_index=1, total_agents=2)
    assert run_compile_phase("phase", lambda: 7) == 7
    record_agent_stream(ok=False, elapsed_seconds=0.1, input_tokens=0, output_tokens=0)
    assert snapshot_metrics().counters.get("abt.run.agent.failed") == 1


def test_llm_span_ends_and_otel_initialises_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    ended: list[str] = []

    class _FakeSpan:
        def end(self) -> None:
            ended.append("end")

    monkeypatch.setattr(
        "abt.infra.observability.langchain_callbacks.start_manual_span",
        lambda *_a, **_k: _FakeSpan(),
    )
    from abt.infra.observability.langchain_callbacks import ObservabilityCallback

    cb = ObservabilityCallback(run_id="run-1", agent_name="agent-a")
    run_id = uuid4()
    cb.on_chat_model_start({"name": "gpt-4"}, [[]], run_id=run_id)
    msg = AIMessage(content="ok", usage_metadata={"input_tokens": 4, "output_tokens": 1, "total_tokens": 5})
    cb.on_llm_end(LLMResult(generations=[[ChatGeneration(message=msg)]]), run_id=run_id)

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    reset_otel_for_tests()
    fake_counter, _ = _install_fake_otel_modules(monkeypatch)
    from abt.infra.observability import otel as otel_mod

    assert otel_mod._ensure_otel() is True
    assert otel_mod._ensure_otel() is True
    with otel_mod.start_span("abt.test.span"):
        pass
    otel_mod.export_counter("abt.cached.counter", 1)
    fake_counter.add.assert_called()
    assert ended == ["end"]


def test_braintrust_logger_inits_once_and_missing_package_disables_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    fake_handler = MagicMock()
    fake_bt = SimpleNamespace(init_logger=MagicMock())
    fake_langchain = SimpleNamespace(BraintrustCallbackHandler=MagicMock(return_value=fake_handler))
    monkeypatch.setitem(sys.modules, "braintrust", fake_bt)
    monkeypatch.setitem(sys.modules, "braintrust.integrations", SimpleNamespace(MCPIntegration=MagicMock()))
    monkeypatch.setitem(sys.modules, "braintrust.integrations.langchain", fake_langchain)
    assert get_braintrust_callback() is fake_handler
    get_braintrust_callback()
    fake_bt.init_logger.assert_called_once_with(project="abt-core")

    reset_braintrust_for_tests()
    original_import = builtins.__import__

    def fail_braintrust(
        name: str, globals: object = None, locals: object = None, fromlist: tuple[str, ...] = (), level: int = 0
    ):
        if name == "braintrust":
            raise ImportError("braintrust not installed")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_braintrust)
    assert get_braintrust_callback() is None

    # Self-contained cleanup: don't rely solely on the module's autouse fixture
    # teardown ordering to reset the process-global _init singleton this test
    # mutates twice above.
    reset_braintrust_for_tests()


@pytest.mark.asyncio
async def test_run_agent_stream_finalizes_observability_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    reset_metrics_for_tests()

    async def astream(*_a, **_kw):
        raise RuntimeError("stream failed")
        yield {"type": "custom", "data": {}}  # pragma: no cover

    with pytest.raises(RuntimeError, match="stream failed"):
        await run_agent_stream(
            agent=SimpleNamespace(astream=astream),
            initial_messages=[],
            skill_files={},
            sink=NullRunOutputSink(),
            thread_id="t1",
            stream_callbacks=[TokenAuditCallback()],
            run_id="run-obs",
            agent_name="agent-a",
        )
    assert snapshot_metrics().counters.get("abt.run.agent.failed") == 1


def test_observability_scope_installs_the_event_bridge_only_inside(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.infra.observability import event_bridge as bridge_mod

    with bridge_mod.observability_scope():
        assert bridge_mod._state.installed is True
    assert bridge_mod._state.installed is False


def _taskgroup_failure(cause: BaseException) -> BaseExceptionGroup:
    return BaseExceptionGroup("unhandled errors in a TaskGroup", [cause])


def _real_braintrust_handler(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[str | None]]:
    """The real ``BraintrustCallbackHandler`` (network off) plus the ``error=`` values it would log."""
    pytest.importorskip("braintrust.integrations.langchain")
    monkeypatch.setenv("BRAINTRUST_API_KEY", "test-key")
    monkeypatch.setattr("braintrust.init_logger", MagicMock())
    handler = get_braintrust_callback()
    logged: list[str | None] = []
    monkeypatch.setattr(handler, "_end_span", lambda run_id, **kw: logged.append(kw.get("error")))
    return handler, logged


@pytest.mark.parametrize("callback", ["on_llm_error", "on_chain_error", "on_tool_error", "on_retriever_error"])
def test_braintrust_span_error_unwraps_exception_group(monkeypatch: pytest.MonkeyPatch, callback: str) -> None:
    """The span error is the root cause, not ``unhandled errors in a TaskGroup (1 sub-exception)``."""
    handler, logged = _real_braintrust_handler(monkeypatch)

    cause = ConnectionError("502 Bad Gateway for url 'https://mcp.example.com/' Bearer abcdefghijklmnop0123456789")
    getattr(handler, callback)(_taskgroup_failure(cause), run_id=uuid4())

    assert len(logged) == 1
    assert logged[0].startswith("ConnectionError: 502 Bad Gateway for url 'https://mcp.example.com/'")
    assert "TaskGroup" not in logged[0]
    assert "abcdefghijklmnop" not in logged[0]


def test_braintrust_span_error_keeps_plain_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, logged = _real_braintrust_handler(monkeypatch)

    handler.on_tool_error(ValueError("bad alert_id"), run_id=uuid4())

    assert logged == ["bad alert_id"]


def test_braintrust_wrapper_skips_callbacks_the_handler_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A braintrust release that drops an ``on_*_error`` callback must not break tracing setup."""
    from abt.infra.observability.braintrust_callbacks import _with_unwrapped_errors

    handler = SimpleNamespace(on_tool_error=MagicMock())
    assert _with_unwrapped_errors(handler) is handler
    assert not hasattr(handler, "on_llm_error")


@pytest.mark.asyncio
async def test_braintrust_span_error_for_tool_failing_inside_a_taskgroup(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through LangChain: a tool whose call fails in an anyio TaskGroup (as MCP tools do).

    Guards the whole chain — a langchain-core or braintrust upgrade that changes how a tool
    failure reaches the handler turns this red instead of silently re-opening the opaque span.
    """
    import anyio
    from langchain_core.tools import StructuredTool

    handler, logged = _real_braintrust_handler(monkeypatch)

    async def get_monitor_report(alert_id: str) -> str:
        async def call_server() -> None:
            raise ConnectionError("502 Bad Gateway for url 'https://mcp.example.com/'")

        async with anyio.create_task_group() as tg:
            tg.start_soon(call_server)
        return "unreachable"

    tool = StructuredTool.from_function(coroutine=get_monitor_report, name="get_monitor_report", description="d")

    with pytest.raises(BaseExceptionGroup, match="TaskGroup"):
        await tool.ainvoke({"alert_id": "a-1"}, config={"callbacks": [handler]})

    assert logged == ["ConnectionError: 502 Bad Gateway for url 'https://mcp.example.com/'"]
