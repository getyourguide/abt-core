from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from abt.runtime.routing_common import evaluate_conditions


@dataclass(frozen=True, slots=True)
class _Cond:
    """Minimal ``ConditionLike`` stand-in — mirrors the workflow executor's own duck type."""

    field: str | None
    op: str | None
    value: Any
    agent: str | None = None
    response: str | None = None


def test_evaluate_conditions_operators() -> None:
    cases = [
        ("gt", 0.8, 0.7, True),
        ("gt", 0.7, 0.7, False),
        ("gte", 0.7, 0.7, True),
        ("gte", 0.5, 0.7, False),
        ("lt", 0.5, 0.7, True),
        ("lte", 0.7, 0.7, True),
        ("eq", "billing", "billing", True),
        ("eq", "technical", "billing", False),
        ("ne", "technical", "billing", True),
        ("in", "billing", ["billing", "technical"], True),
        ("not_in", "general", ["billing", "technical"], True),
    ]
    fallback = _Cond(field=None, op=None, value=None, agent="fallback")
    for op, actual, expected, matches in cases:
        field = "confidence" if isinstance(actual, float) else "category"
        conditions = [_Cond(field=field, op=op, value=expected, agent="matched")]
        winner = evaluate_conditions(conditions, fallback, {field: actual})
        assert winner.agent == ("matched" if matches else "fallback"), (op, actual, expected)


def test_evaluate_conditions_first_match_wins_in_declared_order() -> None:
    conditions = [
        _Cond(field="confidence", op="gte", value=0.7, agent="escalate"),
        _Cond(field="confidence", op="gte", value=0.5, agent="review"),
    ]
    fallback = _Cond(field=None, op=None, value=None, agent="general")
    assert evaluate_conditions(conditions, fallback, {"confidence": 0.9}).agent == "escalate"
    assert evaluate_conditions(conditions, fallback, {"confidence": 0.6}).agent == "review"
    assert evaluate_conditions(conditions, fallback, {"confidence": 0.1}).agent == "general"


def test_evaluate_conditions_missing_field_falls_through_to_fallback() -> None:
    conditions = [_Cond(field="confidence", op="gte", value=0.7, agent="escalate")]
    fallback = _Cond(field=None, op=None, value=None, agent="general")
    assert evaluate_conditions(conditions, fallback, {}).agent == "general"


def test_evaluate_conditions_response_and_none_routes() -> None:
    conditions = [_Cond(field="category", op="eq", value="spam", agent="__none__")]
    fallback = _Cond(field=None, op=None, value=None, response="Thanks, no action needed.")
    spam = evaluate_conditions(conditions, fallback, {"category": "spam"})
    assert spam.agent == "__none__"
    other = evaluate_conditions(conditions, fallback, {"category": "billing"})
    assert other.response == "Thanks, no action needed."


def test_evaluate_conditions_empty_list_returns_fallback() -> None:
    fallback = _Cond(field=None, op=None, value=None, agent="general")
    assert evaluate_conditions([], fallback, {"confidence": 0.9}).agent == "general"


def test_evaluate_conditions_unsupported_op_falls_through_to_fallback(caplog) -> None:
    """An op that bypassed compile-time validation (e.g. hand-built) must not KeyError."""
    bad = _Cond(field="confidence", op="~=", value=0.7, agent="escalate")
    fallback = _Cond(field=None, op=None, value=None, agent="general")
    with caplog.at_level("WARNING"):
        winner = evaluate_conditions([bad], fallback, {"confidence": 0.9})
    assert winner.agent == "general"
    assert "could not be evaluated" in caplog.text


def test_evaluate_conditions_type_error_is_logged(caplog) -> None:
    conditions = [_Cond(field="confidence", op="gte", value=0.7, agent="escalate")]
    fallback = _Cond(field=None, op=None, value=None, agent="general")
    with caplog.at_level("WARNING"):
        winner = evaluate_conditions(conditions, fallback, {"confidence": "not-a-number"})
    assert winner.agent == "general"
    assert "could not be evaluated" in caplog.text
