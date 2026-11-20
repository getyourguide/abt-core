"""Tests for structured token observability in TokenAuditCallback."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from uuid import uuid4

from abt.infra.llm.logging_callback import TokenAuditCallback

# ---------------------------------------------------------------------------
# on_chat_model_start
# ---------------------------------------------------------------------------


def test_on_chat_model_start_logs_summary(caplog) -> None:
    cb = TokenAuditCallback()
    from langchain_core.messages import HumanMessage

    msgs = [[HumanMessage(content="hello world")]]
    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_chat_model_start({}, msgs, run_id=uuid4())

    summary = next(r for r in caplog.records if "MODEL CALL #1" in r.message)
    assert "1 messages" in summary.message


def test_on_chat_model_start_warns_large_context(caplog, monkeypatch) -> None:
    cb = TokenAuditCallback()
    from langchain_core.messages import HumanMessage

    monkeypatch.setattr(
        "abt.infra.llm.logging_callback.get_settings", lambda: SimpleNamespace(token_audit_warning_threshold=10)
    )
    big_content = "hello world " * 10
    msgs = [[HumanMessage(content=big_content)]]
    with caplog.at_level(logging.WARNING, logger="abt.infra.llm.logging_callback"):
        cb.on_chat_model_start({}, msgs, run_id=uuid4())

    assert any("approaching limit" in r.message for r in caplog.records)


def test_on_chat_model_start_increments_call_count(caplog) -> None:
    cb = TokenAuditCallback()
    from langchain_core.messages import HumanMessage

    msgs = [[HumanMessage(content="x")]]
    rid1, rid2 = uuid4(), uuid4()
    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_chat_model_start({}, msgs, run_id=rid1)
        cb.on_chat_model_start({}, msgs, run_id=rid2)

    assert cb._model_call_count == 2


# ---------------------------------------------------------------------------
# on_llm_end
# ---------------------------------------------------------------------------


def _fake_llm_result(input_tokens: int | None, output_tokens: int | None):
    """Build a plain namespace mimicking LLMResult structure (avoids pydantic construction)."""
    if input_tokens is not None:
        usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": (input_tokens or 0) + (output_tokens or 0),
        }
        msg = SimpleNamespace(usage_metadata=usage)
    else:
        msg = SimpleNamespace(usage_metadata=None)
    gen = SimpleNamespace(message=msg)
    return SimpleNamespace(generations=[[gen]])


def test_on_llm_end_logs_token_usage(caplog) -> None:
    cb = TokenAuditCallback()
    cb._model_call_count = 1
    result = _fake_llm_result(100, 50)

    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_llm_end(result, run_id=uuid4())

    assert any("input_tokens=100" in r.message for r in caplog.records)
    assert any("output_tokens=50" in r.message for r in caplog.records)


def test_on_llm_end_handles_missing_usage(caplog) -> None:
    cb = TokenAuditCallback()
    cb._model_call_count = 1
    result = _fake_llm_result(None, None)

    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_llm_end(result, run_id=uuid4())

    assert any("no usage metadata" in r.message for r in caplog.records)


def test_on_llm_end_handles_empty_generations(caplog) -> None:
    cb = TokenAuditCallback()
    cb._model_call_count = 1
    result = SimpleNamespace(generations=[[]])

    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_llm_end(result, run_id=uuid4())

    assert any("no usage metadata" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# on_tool_start / on_tool_end / on_tool_error (existing + expanded)
# ---------------------------------------------------------------------------


def test_tool_metric_logs_start_and_success(caplog):
    cb = TokenAuditCallback()
    rid = uuid4()
    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_tool_start({"name": "search_code"}, '{"q":"x"}', run_id=rid)
        cb.on_tool_end({"ok": True}, run_id=rid)

    metrics = [r.message for r in caplog.records if r.message.startswith("[TOOL_METRIC]")]
    assert len(metrics) >= 2
    start = json.loads(metrics[0].split(" ", 1)[1])
    end = json.loads(metrics[1].split(" ", 1)[1])
    assert start["status"] == "start"
    assert start["tool_name"] == "search_code"
    assert end["status"] == "success"
    assert end["tool_name"] == "search_code"
    assert isinstance(end["latency_ms"], int)


def test_tool_metric_logs_error(caplog):
    cb = TokenAuditCallback()
    rid = uuid4()
    with caplog.at_level(logging.ERROR, logger="abt.infra.llm.logging_callback"):
        cb.on_tool_start({"name": "getTable"}, "{}", run_id=rid)
        cb.on_tool_error(RuntimeError("boom"), run_id=rid)

    metrics = [r.message for r in caplog.records if r.message.startswith("[TOOL_METRIC]")]
    assert len(metrics) >= 1
    payload = json.loads(metrics[-1].split(" ", 1)[1])
    assert payload["status"] == "error"
    assert payload["tool_name"] == "getTable"
    assert payload["error_class"] == "RuntimeError"


def test_tool_error_logs_root_cause_of_exception_group(caplog):
    """An MCP failure arrives wrapped in a TaskGroup ExceptionGroup; the log must name the real cause."""
    cb = TokenAuditCallback()
    rid = uuid4()
    error = BaseExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("502 Bad Gateway")])
    with caplog.at_level(logging.ERROR, logger="abt.infra.llm.logging_callback"):
        cb.on_tool_start({"name": "get_monitor_report"}, "{}", run_id=rid)
        cb.on_tool_error(error, run_id=rid)

    audit = [r.message for r in caplog.records if "TOOL_ERROR" in r.message]
    assert audit == ["[TOKEN_AUDIT] TOOL_ERROR   ConnectionError: 502 Bad Gateway"]
    payload = json.loads(
        [r.message for r in caplog.records if r.message.startswith("[TOOL_METRIC]")][-1].split(" ", 1)[1]
    )
    assert payload["error_class"] == "ExceptionGroup"
    assert payload["root_cause_class"] == "ConnectionError"


def test_tool_end_with_dict_output_serializes_json(caplog) -> None:
    cb = TokenAuditCallback()
    rid = uuid4()
    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_tool_start({"name": "fetch"}, "", run_id=rid)
        cb.on_tool_end({"key": "value", "count": 3}, run_id=rid)

    end_record = next(r for r in caplog.records if "TOOL_END" in r.message)
    assert "output_chars" in end_record.message


def test_tool_end_without_prior_start_uses_unknown_defaults(caplog) -> None:
    cb = TokenAuditCallback()
    rid = uuid4()
    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_tool_end("result", run_id=rid)

    end_record = next(r for r in caplog.records if "TOOL_END" in r.message)
    assert end_record is not None


def test_tool_metric_payload_bytes_uses_utf8_bytes(caplog) -> None:
    cb = TokenAuditCallback()
    rid = uuid4()
    with caplog.at_level(logging.INFO, logger="abt.infra.llm.logging_callback"):
        cb.on_tool_start({"name": "unicode_tool"}, "á", run_id=rid)
        cb.on_tool_end("é", run_id=rid)

    metrics = [r.message for r in caplog.records if r.message.startswith("[TOOL_METRIC]")]
    start = json.loads(metrics[0].split(" ", 1)[1])
    end = json.loads(metrics[1].split(" ", 1)[1])
    assert start["payload_bytes"] == len("á".encode())
    assert end["input_bytes"] == len("á".encode())
    assert end["payload_bytes"] == len("é".encode())
