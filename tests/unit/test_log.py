from __future__ import annotations

import json
import logging

import pytest

from abt.log import JsonLineFormatter, get_logger, json_logging_enabled


def test_get_logger_requires_name() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        get_logger("")


def test_get_logger_returns_std_logger() -> None:
    logger = get_logger("abt.test")
    assert callable(getattr(logger, "info", None))
    assert callable(getattr(logger, "bind", None))


def test_json_line_formatter_basic() -> None:
    fmt = JsonLineFormatter()
    rec = logging.LogRecord("n", logging.WARNING, __file__, 1, "hello", (), None)
    line = fmt.format(rec)
    data = json.loads(line)
    assert data["level"] == "WARNING"
    assert data["msg"] == "hello"


def test_json_logging_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_JSON_LOGGING", raising=False)
    assert json_logging_enabled() is False
    monkeypatch.setenv("ABT_JSON_LOGGING", "1")
    assert json_logging_enabled() is True


def test_json_line_formatter_includes_exc_info() -> None:
    fmt = JsonLineFormatter()
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        exc_info = sys.exc_info()
    rec = logging.LogRecord("n", logging.ERROR, __file__, 1, "fail", (), exc_info)
    line = fmt.format(rec)
    assert "exc_info" in line
    assert "boom" in line


def test_json_line_formatter_includes_run_id_when_present() -> None:
    fmt = JsonLineFormatter()
    rec = logging.LogRecord("n", logging.INFO, __file__, 1, "hi", (), None)
    rec.run_id = "dispatch_wf_abc12345"
    assert json.loads(fmt.format(rec))["run_id"] == "dispatch_wf_abc12345"


def test_json_line_formatter_omits_placeholder_run_id() -> None:
    fmt = JsonLineFormatter()
    rec = logging.LogRecord("n", logging.INFO, __file__, 1, "hi", (), None)
    rec.run_id = "-"
    assert "run_id" not in json.loads(fmt.format(rec))


def test_json_line_formatter_promotes_bound_extras() -> None:
    """structlog-bound context (workflow, channel_id, ...) becomes first-class JSON fields."""
    fmt = JsonLineFormatter()
    rec = logging.LogRecord("n", logging.INFO, __file__, 1, "dispatching", (), None)
    # structlog's render_to_log_kwargs attaches bound keys as record attributes.
    rec.workflow = "wf1"
    rec.channel_id = "C1"
    rec.event_type = "app_mention"
    out = json.loads(fmt.format(rec))
    assert out["workflow"] == "wf1"
    assert out["channel_id"] == "C1"
    assert out["event_type"] == "app_mention"
    # Standard LogRecord noise must NOT leak into the payload.
    assert "pathname" not in out
    assert "levelno" not in out


def test_run_id_log_filter_reads_contextvar() -> None:
    from abt.infra.cli_logging import RunIdLogFilter
    from abt.infra.run_identity import run_id_context_scope

    filt = RunIdLogFilter()
    rec = logging.LogRecord("n", logging.INFO, __file__, 1, "hi", (), None)
    filt.filter(rec)
    assert rec.run_id == "-"  # no active scope

    rec2 = logging.LogRecord("n", logging.INFO, __file__, 1, "hi", (), None)
    with run_id_context_scope("dispatch_wf_abc12345"):
        filt.filter(rec2)
    assert rec2.run_id == "dispatch_wf_abc12345"
