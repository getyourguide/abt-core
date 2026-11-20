"""Shared read/write helpers for run-level guardrail telemetry.

Middleware reads/writes :class:`~abt.contracts.types.RunGuardrailSummary` via the
LangGraph ``configurable`` dict (``_abt_guardrails``), populated by
:mod:`abt.core.components.stream_processor` for each stream attempt.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

try:
    from langgraph.config import get_config as _lg_get_config
except ImportError:  # pragma: no cover
    _lg_get_config = None  # type: ignore[assignment]

from abt.log import get_logger

if TYPE_CHECKING:
    from abt.contracts.types import RunGuardrailSummary

logger = get_logger(__name__)


def read_guardrails_summary() -> RunGuardrailSummary | None:
    """Return the active run's mutable guardrail accumulator, or ``None`` off-graph."""
    if _lg_get_config is None:
        return None
    try:
        cfg = _lg_get_config()
        configurable = cfg.get("configurable") or {}
        if not configurable.get("_abt_guardrails_owner", False):
            return None
        summary = configurable.get("_abt_guardrails")
        return summary if summary is not None else None
    except Exception as exc:
        logger.debug("[GUARDRAIL] could not read guardrails from config: %s", exc)
        return None
