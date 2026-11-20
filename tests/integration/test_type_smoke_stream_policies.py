"""Orchestrator stream policies (hard timeout, retry, token budget) via type_smoke AgentConfig."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.core.components.policies import LlmStreamRetryPolicy
from abt.core.components.stream_processor import StreamRunOutcome
from abt.core.orchestrator import run_agent
from abt.infra.llm.logging_callback import TokenAuditCallback

pytestmark = pytest.mark.integration


@patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
@patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
def test_type_smoke_run_agent_passes_execution_policies_without_hard_timeout_when_unset(
    _mock_create,
    mock_stream,
    _patch_runtime_deps,
    type_smoke_root: Path,
    build_type_smoke_config,
    tmp_path: Path,
) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "model-leaf")
    mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
    rr = tmp_path / "run_results"
    rr.mkdir(parents=True)

    asyncio.run(run_agent(cfg, "ping", run_results_dir=rr))

    kw = mock_stream.call_args.kwargs
    pol = kw["execution_policies"]
    assert pol.hard_timeout_seconds is None
    assert isinstance(pol.retry, LlmStreamRetryPolicy)
    assert pol.retry.max_attempts >= 1


@patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
@patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
def test_type_smoke_run_agent_passes_explicit_hard_timeout_seconds_to_stream(
    _mock_create,
    mock_stream,
    _patch_runtime_deps,
    type_smoke_root: Path,
    build_type_smoke_config,
    tmp_path: Path,
) -> None:
    base = build_type_smoke_config(type_smoke_root, "model-leaf")
    cfg = replace(base, graceful_timeout_seconds=2.5, hard_timeout_seconds=62.5)
    mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
    rr = tmp_path / "run_results2"
    rr.mkdir(parents=True)

    asyncio.run(run_agent(cfg, "ping", run_results_dir=rr))

    assert mock_stream.call_args.kwargs["execution_policies"].hard_timeout_seconds == pytest.approx(62.5)


@patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
@patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
def test_type_smoke_stream_callbacks_token_audit_is_observability_only(
    _mock_create,
    mock_stream,
    _patch_runtime_deps,
    type_smoke_root: Path,
    build_type_smoke_config,
    tmp_path: Path,
) -> None:
    """TokenAuditCallback is observability-only; budget enforcement lives in middleware."""
    base = build_type_smoke_config(type_smoke_root, "model-leaf")
    mw_decls = list(base.middleware_declarations)
    mw_decls.append({"model_call_limit": {"max_model_calls": 17}})
    mw_decls.append({"token_budget": {"max_total_tokens": 9000}})
    cfg = replace(base, middleware_declarations=mw_decls)
    mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
    rr = tmp_path / "run_results3"
    rr.mkdir(parents=True)

    asyncio.run(run_agent(cfg, "ping", run_results_dir=rr))

    cbs = mock_stream.call_args.kwargs["stream_callbacks"]
    assert len(cbs) == 1
    assert isinstance(cbs[0], TokenAuditCallback)
    assert not hasattr(cbs[0], "_max_model_calls"), "callback must not enforce model call limits"
    assert not hasattr(cbs[0], "_max_total_tokens"), "callback must not enforce token limits"


@patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
@patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
def test_type_smoke_frontmatter_guardrails_resolve_to_stream_policies(
    _mock_create,
    mock_stream,
    _patch_runtime_deps,
    type_smoke_root: Path,
    build_type_smoke_config,
    tmp_path: Path,
) -> None:
    """``agents/stream-policies-doc.md`` encodes caps; manifest build must feed orchestrator."""
    cfg = build_type_smoke_config(type_smoke_root, "stream-policies-doc")
    assert cfg.graceful_timeout_seconds == pytest.approx(30.0)
    mmc = [e for e in cfg.middleware_declarations if "model_call_limit" in e]
    mtt = [e for e in cfg.middleware_declarations if "token_budget" in e]
    assert mmc and mmc[0]["model_call_limit"]["max_model_calls"] == 3
    assert mtt and mtt[0]["token_budget"]["max_total_tokens"] == 12000

    mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
    rr = tmp_path / "run_results4"
    rr.mkdir(parents=True)
    asyncio.run(run_agent(cfg, "ping", run_results_dir=rr))

    pol = mock_stream.call_args.kwargs["execution_policies"]
    assert pol.hard_timeout_seconds == pytest.approx(90.0)
    cbs = mock_stream.call_args.kwargs["stream_callbacks"]
    assert len(cbs) == 1
    assert isinstance(cbs[0], TokenAuditCallback)
