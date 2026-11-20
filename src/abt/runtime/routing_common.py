"""Shared conditional-edge evaluation machinery, reused verbatim by the workflow executor.

Conditional-edge evaluation: :func:`evaluate_conditions` and
:data:`CONDITION_OPS` — is the one implementation the workflow executor's conditional-edge
evaluation (rule 9) reuses rather than re-implementing
(see ``abt.core.orchestrator.workflow_executor._select_slot``).
"""

from __future__ import annotations

import operator as _operator
from collections.abc import Sequence
from typing import Any, Protocol

from abt.log import get_logger

logger = get_logger(__name__)

__all__ = [
    "CONDITION_OPS",
    "ConditionLike",
    "evaluate_conditions",
]

#: Comparison callables for each named operator accepted on a ``conditions:`` entry's ``op:``.
CONDITION_OPS: dict[str, Any] = {
    "gt": _operator.gt,
    "gte": _operator.ge,
    "lt": _operator.lt,
    "lte": _operator.le,
    "eq": _operator.eq,
    "ne": _operator.ne,
    "in": lambda actual, expected: actual in expected,
    "not_in": lambda actual, expected: actual not in expected,
}


class ConditionLike(Protocol):
    """Structural shape :func:`evaluate_conditions` reads from each conditions entry."""

    field: str | None
    op: str | None
    value: Any


def evaluate_conditions(conditions: Sequence[ConditionLike], fallback: Any, structured: dict[str, Any]) -> Any:
    """Return the first matching ``conditions:`` entry, else *fallback*.

    *conditions* is walked in declared order (first match wins); *structured* is an
    upstream agent's ``RunResult.structured`` (parsed-JSON dict). Compile-time validation
    guarantees every entry in *conditions* has a ``field:``/``op:``, so *fallback* —
    the separate, always-required fallback target — is returned whenever nothing matches.
    """
    for cond in conditions:
        field, op = cond.field, cond.op
        if field is None or op is None or field not in structured:
            continue
        try:
            matched = CONDITION_OPS[op](structured[field], cond.value)
        except (TypeError, KeyError):
            # TypeError: e.g. comparing a string field with a numeric operator.
            # KeyError: an unsupported op slipped past compile-time validation.
            # Either way, treat as no match rather than crashing the whole evaluation.
            logger.warning(
                "evaluate_conditions: condition on field %r (op=%r, value=%r) could not be "
                "evaluated against %r — treating as no match.",
                field,
                op,
                cond.value,
                structured.get(field),
            )
            continue
        if matched:
            return cond
    return fallback
