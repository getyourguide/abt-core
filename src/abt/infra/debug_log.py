"""Grep-friendly DEBUG events with consistent truncation (use with ``abt --debug``)."""

from __future__ import annotations

import logging
from typing import Any

import orjson

from abt.infra.redaction import redact_sensitive_values

logger = logging.getLogger(__name__)


def preview_text_for_log(s: str, *, max_len: int = 400) -> str:
    """Short, single-line preview for DEBUG logs (avoids huge log lines)."""
    t = (s or "").replace("\n", "\\n")
    if len(t) <= max_len:
        return t
    return f"{t[:max_len]}…(+{len(t) - max_len} chars)"


def _tf_log_value(val: Any, *, str_max: int = 400, list_item_max: int = 220) -> Any:
    """Normalize values for DEBUG output (truncate strings / lists of strings)."""
    if isinstance(val, str):
        return preview_text_for_log(val, max_len=str_max)
    if isinstance(val, list) and val and isinstance(val[0], str):
        return [preview_text_for_log(x, max_len=list_item_max) for x in val]
    return val


def is_debug_log_enabled() -> bool:
    """True when this module's DEBUG records would be emitted (e.g. ``abt --debug``)."""
    return logger.isEnabledFor(logging.DEBUG)


def _field_for_log(raw: Any) -> Any:
    """Normalize values for DEBUG (truncate strings, JSON-preview dicts, reuse list/str rules)."""
    if isinstance(raw, dict):
        raw = redact_sensitive_values(raw)
        try:
            body = orjson.dumps(raw, default=str).decode()
        except (TypeError, ValueError):
            body = str(raw)
        return preview_text_for_log(body, max_len=400)
    return _tf_log_value(raw)


def log_debug_event(tag: str, event: str, **fields: Any) -> None:
    """Emit one DEBUG line. *tag* should look like ``'[RETRIEVER]'`` (including brackets).

    Field values are normalized via the same rules as workflow transformer logs.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    prefix = tag if tag.startswith("[") and tag.endswith("]") else f"[{tag}]"
    parts: list[str] = [f"{prefix} {event}"]
    for key, raw in fields.items():
        parts.append(f"{key}={_field_for_log(raw)!r}")
    logger.debug(" ".join(parts))


__all__ = ["is_debug_log_enabled", "log_debug_event", "preview_text_for_log"]
