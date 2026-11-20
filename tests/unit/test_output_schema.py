"""Tests for output contract parsing, Pydantic validation, and orchestrator wiring."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from deepagents.backends import StateBackend
from deepagents.middleware.subagents import CompiledSubAgent
from langchain.agents.structured_output import ToolStrategy
from pydantic import BaseModel, Field

from abt.core.components.output_schema_step import apply_output_schema_validation
from abt.core.components.types import RunResult
from abt.infra.llm.structured_output_repair import minimal_structured_output_repair_message
from abt.runtime import AgentConfig, create_agent_from_config
from abt.runtime.output_schema import parse_model_output_json, validate_model_text_against_contract


class _NumModel(BaseModel):
    n: float = Field(ge=0, le=1)


def test_parse_model_output_json_plain_object() -> None:
    assert parse_model_output_json('  {"x": 1}  ') == {"x": 1}


def test_parse_model_output_json_fenced() -> None:
    text = 'Preamble\n```json\n{"ok": true}\n```\n'
    assert parse_model_output_json(text) == {"ok": True}


def test_parse_model_output_json_invalid_fence_then_embedded_object() -> None:
    """Fence inner JSON fails; fallback finds first ``{`` and raw-decodes."""
    text = '```json\nNOT_JSON\n```\ntrailing {"n": 0.25}'
    assert parse_model_output_json(text) == {"n": 0.25}


def test_parse_model_output_json_raises_when_no_json_recoverable() -> None:
    with pytest.raises(json.JSONDecodeError, match="Could not parse JSON"):
        parse_model_output_json("no braces here")


def test_validate_model_text_against_contract_ok() -> None:
    inst, err = validate_model_text_against_contract('{"n": 0.5}', _NumModel)
    assert err is None
    assert inst is not None
    assert inst.n == 0.5


def test_validate_model_text_against_contract_field_fail() -> None:
    inst, err = validate_model_text_against_contract('{"n": 2}', _NumModel)
    assert inst is None
    assert err is not None
    assert "Contract validation failed" in err
    assert "n:" in err


def test_validate_model_text_against_contract_bad_json() -> None:
    inst, err = validate_model_text_against_contract("not json", _NumModel)
    assert inst is None
    assert err is not None
    assert "not valid JSON" in err


def test_apply_output_schema_validation_sets_structured() -> None:
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    dep = RunResult(ok=True, agent_name="u", input_tokens=1, output_tokens=2)
    base = RunResult(
        ok=True,
        text='{"n": 0.25}',
        dep_results=(dep,),
        agent_name="head",
    )
    out = apply_output_schema_validation(cfg, base)
    assert out.ok is True
    assert out.structured == {"n": 0.25}
    assert out.dep_results == (dep,)
    assert out.agent_name == "head"


def test_apply_output_schema_validation_logs_ok(caplog: pytest.LogCaptureFixture) -> None:
    cfg = AgentConfig(name="agent-x", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text='{"n": 0.5}')
    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        out = apply_output_schema_validation(cfg, base)
    assert out.ok
    assert "[OUTPUT_SCHEMA] validation_ok" in caplog.text
    assert "agent-x" in caplog.text


def test_apply_output_schema_validation_logs_fail(caplog: pytest.LogCaptureFixture) -> None:
    cfg = AgentConfig(name="agent-y", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text='{"n": 99}')
    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        out = apply_output_schema_validation(cfg, base)
    assert not out.ok
    assert "[OUTPUT_SCHEMA] validation_failed" in caplog.text


def test_apply_output_schema_validation_fails_returns_error() -> None:
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text='{"n": 9}')
    out = apply_output_schema_validation(cfg, base)
    assert out.ok is False
    assert "Contract validation failed" in (out.error or "")
    assert out.structured is None


def test_apply_output_schema_skips_when_no_schema() -> None:
    cfg = AgentConfig(name="a", system_prompt="s")
    base = RunResult(ok=True, text="not json")
    out = apply_output_schema_validation(cfg, base)
    assert out is base


def test_apply_output_schema_skips_when_no_text() -> None:
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text="   ")
    out = apply_output_schema_validation(cfg, base)
    assert out is base


def test_create_agent_passes_response_format_for_vanilla() -> None:
    cfg = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[],
        output_schema=_NumModel,
    )
    fake_model = MagicMock()
    fake_agent = MagicMock()
    with patch("abt.runtime.agent_factory.get_model", return_value=fake_model):
        with patch("abt.runtime.agent_factory.lc_create_agent", return_value=fake_agent) as m:
            create_agent_from_config(cfg, run_results_dir=Path("/tmp/abt-rr"), checkpointer=MagicMock())
    rf = m.call_args.kwargs.get("response_format")
    assert isinstance(rf, ToolStrategy)
    assert rf.handle_errors is minimal_structured_output_repair_message


def test_create_agent_strict_tools_bypasses_repair_message() -> None:
    """`strict_tools: true` uses the raw Pydantic class (AutoStrategy), not `ToolStrategy` —
    the cheap repair message has no effect there; this pins that it's the schema class itself,
    not any `ToolStrategy` wrapper, so a regression that silently changed this would be caught."""
    cfg = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[],
        output_schema=_NumModel,
        strict_tools=True,
    )
    fake_model = MagicMock()
    fake_agent = MagicMock()
    with patch("abt.runtime.agent_factory.get_model", return_value=fake_model):
        with patch("abt.runtime.agent_factory.lc_create_agent", return_value=fake_agent) as m:
            create_agent_from_config(cfg, run_results_dir=Path("/tmp/abt-rr-strict"), checkpointer=MagicMock())
    rf = m.call_args.kwargs.get("response_format")
    assert rf is _NumModel
    assert not isinstance(rf, ToolStrategy)


def test_create_deep_agent_receives_response_format() -> None:
    sub: CompiledSubAgent = {
        "name": "sub1",
        "description": "d",
        "runnable": MagicMock(),
    }
    cfg = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[],
        subagents=[sub],
        output_schema=_NumModel,
    )
    fake_model = MagicMock()
    fake_graph = MagicMock()
    with patch("abt.runtime.agent_factory.get_model", return_value=fake_model):
        with patch("abt.runtime.agent_factory.create_deep_agent", return_value=fake_graph) as m:
            with patch("abt.runtime.agent_factory._backend", return_value=StateBackend()):
                create_agent_from_config(cfg, run_results_dir=Path("/tmp/abt-rr2"), checkpointer=MagicMock())
    rf = m.call_args.kwargs.get("response_format")
    assert isinstance(rf, ToolStrategy)
    assert rf.handle_errors is minimal_structured_output_repair_message


def test_apply_output_schema_validation_simple_namespace_no_schema_attr() -> None:
    cfg = SimpleNamespace(name="a", system_prompt="s")
    base = RunResult(ok=True, text="x")
    out = apply_output_schema_validation(cfg, base)  # type: ignore[arg-type]
    assert out is base


def test_apply_output_schema_validation_skips_on_warning(caplog: pytest.LogCaptureFixture) -> None:
    """When the run was forced to stop (budget/timeout), schema failure is downgraded."""
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text="plain text summary", warning="budget_exhausted")
    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        out = apply_output_schema_validation(cfg, base)
    assert out is base
    assert out.ok is True
    assert "validation_skipped_due_to_warning" in caplog.text


def test_apply_output_schema_validation_fails_truncated_structured_output() -> None:
    """A reply clipped at max_tokens is a broken contract, not an interrupted run: keep ok=False."""
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text='{"n": 0.7', warning="output_truncated")
    out = apply_output_schema_validation(cfg, base)
    assert out.ok is False
    assert out.error
    assert out.structured is None


def test_apply_output_schema_validation_still_parses_valid_json_with_warning() -> None:
    """If the model managed valid JSON despite a warning, it should still be parsed."""
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text='{"n": 0.75}', warning="budget_exhausted")
    out = apply_output_schema_validation(cfg, base)
    assert out.ok is True
    assert out.structured == {"n": 0.75}


def test_apply_output_schema_validation_fallback_from_contract_text() -> None:
    cfg = AgentConfig(name="a", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text="## Slack markdown\nNot JSON")
    out = apply_output_schema_validation(cfg, base, contract_fallback_text='{"n": 0.4}')
    assert out.ok is True
    assert out.structured == {"n": 0.4}
    assert out.text == '{"n": 0.4}'


def test_apply_output_schema_validation_fallback_logs_ok_via_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = AgentConfig(name="fallback-agent", system_prompt="s", output_schema=_NumModel)
    base = RunResult(ok=True, text="markdown only")
    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        out = apply_output_schema_validation(cfg, base, contract_fallback_text='{"n": 0.1}')
    assert out.ok
    assert "[OUTPUT_SCHEMA] validation_ok_via_fallback" in caplog.text
