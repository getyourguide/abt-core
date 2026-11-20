"""Unit tests for orchestrator handler dispatch phase."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from abt.contracts.types import RunResult
from abt.core.handlers.records import HandlerExecutionRecord
from abt.core.orchestrator.handler_dispatch import dispatch_agent_handlers_if_configured


def _config(**overrides):
    cfg = SimpleNamespace(
        name="agent_x",
        on_success=(),
        on_failure=(),
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _failed_handler_record() -> HandlerExecutionRecord:
    return HandlerExecutionRecord(
        class_name="NotifyHandler",
        event="on_success",
        scope="agent",
        ok=False,
        elapsed_ms=1.0,
        error_code="E_HANDLER_FAILED",
        error_message="webhook 500",
        fail_silent=False,
    )


def test_no_handlers_returns_unchanged_result() -> None:
    result = RunResult(ok=True, text="done", agent_name="agent_x")
    out = asyncio.run(dispatch_agent_handlers_if_configured(_config(), result, run_id="rid-1"))
    assert out is result


def test_handlers_dispatch_via_package_namespace() -> None:
    cfg = _config(on_success=("NotifyHandler",))
    result = RunResult(ok=True, text="done", agent_name="agent_x")

    with (
        patch(
            "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
            new=AsyncMock(return_value=()),
        ) as mock_dispatch,
        patch(
            "abt.runtime.project_runtime.get_active_manifest",
            return_value=None,
        ),
        patch(
            "abt.core.orchestrator.resolve_fail_fast",
            return_value=False,
        ) as mock_fail_fast,
    ):
        out = asyncio.run(dispatch_agent_handlers_if_configured(cfg, result, run_id="rid-abc"))

    assert out is result
    mock_dispatch.assert_awaited_once()
    assert mock_dispatch.await_args.kwargs["run_id"] == "rid-abc"
    assert mock_dispatch.await_args.kwargs["event"] == "on_success"
    # Dispatcher always collects every handler record; orchestrator boundary escalates.
    assert mock_dispatch.await_args.kwargs["fail_fast"] is False
    mock_fail_fast.assert_called_once()


def test_fail_fast_escalates_successful_run_when_handler_fails() -> None:
    cfg = _config(on_success=("NotifyHandler",))
    result = RunResult(ok=True, text="done", agent_name="agent_x")

    with (
        patch(
            "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
            new=AsyncMock(return_value=(_failed_handler_record(),)),
        ),
        patch("abt.runtime.project_runtime.get_active_manifest", return_value=None),
        patch("abt.core.orchestrator.resolve_fail_fast", return_value=True),
    ):
        out = asyncio.run(dispatch_agent_handlers_if_configured(cfg, result, run_id="rid-1"))

    assert out.ok is False
    assert "NotifyHandler" in (out.error or "")
    assert len(out.handler_records) == 1


def test_agent_handlers_append_to_existing_records() -> None:
    """Agent handler records must append to any pre-populated ``result.handler_records``."""
    existing = HandlerExecutionRecord(
        class_name="RunLifecycleHandler",
        event="on_end",
        scope="run",
        ok=True,
        elapsed_ms=0.5,
    )
    cfg = _config(on_success=("NotifyHandler",))
    result = RunResult(ok=True, text="done", agent_name="agent_x", handler_records=(existing,))

    with (
        patch(
            "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
            new=AsyncMock(return_value=(_failed_handler_record(),)),
        ),
        patch("abt.runtime.project_runtime.get_active_manifest", return_value=None),
        patch("abt.core.orchestrator.resolve_fail_fast", return_value=False),
    ):
        out = asyncio.run(dispatch_agent_handlers_if_configured(cfg, result, run_id="rid-1"))

    assert [rec.class_name for rec in out.handler_records] == ["RunLifecycleHandler", "NotifyHandler"]
    assert out.ok is False


def test_failed_agent_run_preserves_original_error() -> None:
    cfg = _config(on_failure=("NotifyHandler",))
    agent_error = "model timeout"
    result = RunResult(ok=False, error=agent_error, agent_name="agent_x")

    with (
        patch(
            "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
            new=AsyncMock(return_value=(_failed_handler_record(),)),
        ),
        patch("abt.runtime.project_runtime.get_active_manifest", return_value=None),
        patch("abt.core.orchestrator.resolve_fail_fast", return_value=True),
    ):
        out = asyncio.run(dispatch_agent_handlers_if_configured(cfg, result, run_id="rid-1"))

    assert out.ok is False
    assert out.error == agent_error
    assert len(out.handler_records) == 1
