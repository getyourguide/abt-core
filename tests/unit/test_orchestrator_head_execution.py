"""Unit tests for orchestrator head execution phase.

This module covers ``execute_agent_in_workspace_core``'s own responsibility: running
one head agent's stream and turning it into a ``RunResult``, including folding in
``extra_dep_results`` a caller (e.g. the workflow executor) already collected.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.checkpoint import CheckpointSpec
from abt.contracts.types import RunResult
from abt.core.components.stream_processor import StreamProcessor, StreamRunOutcome
from abt.core.orchestrator.head_execution import execute_agent_in_workspace_core


def _config(**overrides):
    cfg = SimpleNamespace(
        name="head_agent",
        mode="deepagent",
        few_shots=[],
        subagents=[],
        hard_timeout_seconds=None,
        max_model_calls=None,
        max_total_tokens=None,
        output_schema=None,
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _stream_state():
    return SimpleNamespace(deps_for_head=[], head_t0=None, head_span_started=False)


def _mock_backend():
    mock_backend = MagicMock()
    mock_backend.normalize_thread_id = None
    mock_backend.extra_configurable.return_value = {}
    mock_backend.build.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
    mock_backend.build.return_value.__aexit__ = AsyncMock(return_value=False)
    return mock_backend


@pytest.mark.asyncio
async def test_checkpoint_config_error_becomes_value_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a thread_id"):
        await execute_agent_in_workspace_core(
            _config(),
            "prompt",
            thread_context=None,
            thread_id=None,
            run_results_dir=tmp_path,
            rid="rid-1",
            deadline_check=None,
            stream_processor=None,
            processor=MagicMock(spec=StreamProcessor),
            config_name="head_agent",
            sink=MagicMock(),
            safe_stop_stream=lambda _text: None,
            stream_state=_stream_state(),
            checkpoint_spec=CheckpointSpec(backend="sqlite"),
        )


@pytest.mark.asyncio
async def test_successful_head_stream_returns_run_result(tmp_path: Path) -> None:
    processor = MagicMock(spec=StreamProcessor)
    processor.execute = AsyncMock(
        return_value=StreamRunOutcome(
            True,
            "footnote",
            "agent output",
            False,
            ("tool_a",),
            12,
            34,
        )
    )
    sink = MagicMock()
    mock_agent = MagicMock()
    mock_backend = _mock_backend()

    with (
        patch("abt.core.orchestrator.get_backend", return_value=mock_backend),
        patch("abt.core.orchestrator.create_agent_from_config", return_value=mock_agent),
    ):
        result = await execute_agent_in_workspace_core(
            _config(),
            "hello",
            thread_context=None,
            thread_id="thr-1",
            run_results_dir=tmp_path,
            rid="rid-2",
            deadline_check=None,
            stream_processor=None,
            processor=processor,
            config_name="head_agent",
            sink=sink,
            safe_stop_stream=lambda _text: None,
            stream_state=_stream_state(),
        )

    assert result.ok is True
    assert result.text == "agent output"
    assert result.footnote == "footnote"
    assert result.tools_used == ("tool_a",)
    assert result.input_tokens == 12
    assert result.output_tokens == 34
    processor.execute.assert_awaited_once()
    sink.begin_agent_span.assert_called_once()
    sink.end_agent_span.assert_called_once()


@pytest.mark.asyncio
async def test_extra_dep_results_fold_into_head_run_result(tmp_path: Path) -> None:
    """A workflow node's predecessor results (``extra_dep_results``) roll up into this node's
    own footnote/dep chain."""
    predecessor = RunResult(ok=True, agent_name="predecessor", agents_used=("governance",), tools_used=("grep",))
    processor = MagicMock(spec=StreamProcessor)
    processor.execute = AsyncMock(
        return_value=StreamRunOutcome(True, "", "agent output", False, (), 0, 0),
    )
    mock_backend = _mock_backend()

    with (
        patch("abt.core.orchestrator.get_backend", return_value=mock_backend),
        patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()),
    ):
        result = await execute_agent_in_workspace_core(
            _config(),
            "hello",
            thread_context=None,
            thread_id="thr-1",
            run_results_dir=tmp_path,
            rid="rid-3",
            deadline_check=None,
            stream_processor=None,
            processor=processor,
            config_name="head_agent",
            sink=MagicMock(),
            safe_stop_stream=lambda _text: None,
            stream_state=_stream_state(),
            extra_dep_results=(predecessor,),
        )

    assert result.ok is True
    assert result.dep_results == (predecessor,)
    assert "governance" in result.agents_used
    assert "grep" in result.tools_used


async def _run_with_outcome(tmp_path: Path, outcome: StreamRunOutcome):
    processor = MagicMock(spec=StreamProcessor)
    processor.execute = AsyncMock(return_value=outcome)
    sink = MagicMock()
    mock_backend = _mock_backend()

    with (
        patch("abt.core.orchestrator.get_backend", return_value=mock_backend),
        patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()),
    ):
        return await execute_agent_in_workspace_core(
            _config(),
            "hello",
            thread_context=None,
            thread_id="thr-1",
            run_results_dir=tmp_path,
            rid="rid-2",
            deadline_check=None,
            stream_processor=None,
            processor=processor,
            config_name="head_agent",
            sink=sink,
            safe_stop_stream=lambda _text: None,
            stream_state=_stream_state(),
        )


@pytest.mark.asyncio
async def test_warning_with_text_still_returns_ok_result(tmp_path: Path) -> None:
    """Guardrail/recursion warning + partial text: ok=True, warning set, stats forwarded."""
    outcome = StreamRunOutcome(True, "footnote", "partial output", True, ("tool_a",), 12, 34)
    result = await _run_with_outcome(tmp_path, outcome)

    assert result.ok is True
    assert result.warning == "recursion_limit"
    assert result.text == "partial output"
    assert result.tools_used == ("tool_a",)
    assert result.input_tokens == 12
    assert result.output_tokens == 34


@pytest.mark.asyncio
async def test_warning_without_text_returns_failed_result_with_stats(tmp_path: Path) -> None:
    """Guardrail/recursion warning + no text at all: ok=False, but execution stats still forwarded."""
    outcome = StreamRunOutcome(False, "", "", True, ("tool_a",), 12, 34)
    result = await _run_with_outcome(tmp_path, outcome)

    assert result.ok is False
    assert result.warning == "recursion_limit"
    assert "recursion_limit" in result.error
    assert result.tools_used == ("tool_a",)
    assert result.input_tokens == 12
    assert result.output_tokens == 34


@pytest.mark.asyncio
async def test_no_warning_without_text_returns_empty_response_with_no_stats(tmp_path: Path) -> None:
    """No warning, no text: ok=False, "Empty response" — and unlike the warned case, no stats forwarded."""
    outcome = StreamRunOutcome(False, "", "", False, ("tool_a",), 12, 34)
    result = await _run_with_outcome(tmp_path, outcome)

    assert result.ok is False
    assert result.error == "Empty response"
    assert result.tools_used == ()
    assert result.input_tokens == 0
    assert result.output_tokens == 0


@pytest.mark.asyncio
async def test_head_stream_passes_config_meta_and_tags_to_processor(tmp_path: Path) -> None:
    processor = MagicMock(spec=StreamProcessor)
    processor.execute = AsyncMock(return_value=StreamRunOutcome(True, "footnote", "agent output", False, (), 1, 1))
    sink = MagicMock()
    mock_agent = MagicMock()
    mock_backend = _mock_backend()

    with (
        patch("abt.core.orchestrator.get_backend", return_value=mock_backend),
        patch("abt.core.orchestrator.create_agent_from_config", return_value=mock_agent),
    ):
        await execute_agent_in_workspace_core(
            _config(meta={"team": "growth"}, tags=["finance"]),
            "hello",
            thread_context=None,
            thread_id="thr-1",
            run_results_dir=tmp_path,
            rid="rid-3",
            deadline_check=None,
            stream_processor=None,
            processor=processor,
            config_name="head_agent",
            sink=sink,
            safe_stop_stream=lambda _text: None,
            stream_state=_stream_state(),
        )

    _, kwargs = processor.execute.call_args
    assert kwargs["metadata"] == {"team": "growth"}
    assert kwargs["tags"] == ["finance"]


def test_default_run_in_workspace_resolves_via_package_namespace() -> None:
    """When ``run_in_workspace`` is omitted, it defaults to ``agent_run.run_agent_in_workspace``
    (used by workflow-node/predecessor invocations elsewhere in the orchestrator)."""
    mock_backend = _mock_backend()

    with (
        patch("abt.core.orchestrator.get_backend", return_value=mock_backend),
        patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()),
    ):
        processor = MagicMock(spec=StreamProcessor)
        processor.execute = AsyncMock(
            return_value=StreamRunOutcome(True, "", "ok", False, (), 0, 0),
        )
        result = asyncio.run(
            execute_agent_in_workspace_core(
                _config(),
                "x",
                thread_context=None,
                thread_id="t",
                run_results_dir=Path("/tmp"),
                rid="r",
                deadline_check=None,
                stream_processor=None,
                processor=processor,
                config_name="head_agent",
                sink=MagicMock(),
                safe_stop_stream=lambda _text: None,
                stream_state=_stream_state(),
                checkpoint_spec=CheckpointSpec(backend="memory", thread_id="t"),
            )
        )
        assert result.ok is True
