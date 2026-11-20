"""Centralized logging for abt-core (structlog stdlib bridge)."""

from __future__ import annotations

import logging
import os
from typing import Any

import msgspec.json
import structlog
from structlog.stdlib import (
    LoggerFactory,
    PositionalArgumentsFormatter,
    add_log_level,
    add_logger_name,
    merge_contextvars,
    render_to_log_kwargs,
)
from structlog.stdlib import (
    get_logger as structlog_stdlib_get_logger,
)

_CONFIGURED = False


def _enc_hook(obj: object) -> str:
    return str(obj)


# Attributes present on a vanilla LogRecord plus structlog's own meta keys and
# fields we render explicitly below. Anything on the record NOT in this set is a
# caller/structlog-bound extra (workflow, channel_id, event_type, ...) and gets
# promoted to a first-class JSON field so the log backend can facet on it.
_RESERVED_RECORD_ATTRS: frozenset[str] = (
    frozenset(logging.makeLogRecord({}).__dict__)
    | {"message", "asctime", "taskName"}  # not always in makeLogRecord across versions
    | {"run_id", "level", "logger", "timestamp"}  # rendered explicitly / structlog meta dupes
)


class JsonLineFormatter(logging.Formatter):
    """One JSON object per line (for log aggregators); uses msgspec for encoding."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        run_id = getattr(record, "run_id", None)
        if run_id and run_id != "-":
            payload["run_id"] = run_id
        # Promote structlog-bound context (run_id_context_scope / bound_contextvars)
        # so JSON consumers can query by workflow/channel/event_type, not just grep msg.
        for key, value in record.__dict__.items():
            if key not in _RESERVED_RECORD_ATTRS and not key.startswith("_") and key not in payload:
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return msgspec.json.encode(payload, enc_hook=_enc_hook).decode()


def json_logging_enabled() -> bool:
    """True when ``ABT_JSON_LOGGING`` requests JSON lines on the root console handler."""
    return os.environ.get("ABT_JSON_LOGGING", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _ensure_structlog_configured() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    structlog.configure(
        processors=[
            merge_contextvars,
            PositionalArgumentsFormatter(),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            add_log_level,
            add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            render_to_log_kwargs,
        ],
        context_class=dict,
        logger_factory=LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger | Any:
    """Return a named logger.

    Returns structlog's stdlib-bound logger (a lazy proxy with the same
    API as :class:`~structlog.stdlib.BoundLogger`) that forwards %-style messages
    to :mod:`logging` with
    ``merge_contextvars`` and positional-arg formatting.

    Raises:
        ValueError: If *name* is empty.
    """
    if not name:
        raise ValueError("get_logger() requires a non-empty name argument")
    _ensure_structlog_configured()
    return structlog_stdlib_get_logger(name)
