"""DEBUG logging for workflow transformers (post-agent), parallel to retriever prompt transforms."""

from __future__ import annotations

from typing import Any

from abt.infra.debug_log import _tf_log_value, preview_text_for_log
from abt.log import get_logger

__all__ = ["log_workflow_transformer", "preview_text_for_log"]

logger = get_logger(__name__)


def log_workflow_transformer(event: str, *, name: str, transformer_type: str, **fields: Any) -> None:
    """Single DEBUG entry point for workflow transformer visibility (use with ``abt --debug``).

    Filter on ``[WORKFLOW_TRANSFORMER]`` (and optional ``event`` in the message).
    """
    parts: list[str] = [
        f"[WORKFLOW_TRANSFORMER] {event}",
        f"name={name!r}",
        f"type={transformer_type!r}",
    ]
    for key, raw in fields.items():
        parts.append(f"{key}={_tf_log_value(raw)!r}")
    logger.debug(" ".join(parts))
