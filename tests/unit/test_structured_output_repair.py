"""Unit tests for the output_schema structured-output retry-message repair.

Uses real `pydantic.ValidationError` instances throughout (constructed by actually failing a
real model's `.model_validate()`), not hand-built dicts — the exact shape of `.errors()` is the
whole contract this module depends on.
"""

from __future__ import annotations

from langchain.agents.structured_output import (
    OutputToolBinding,
    StructuredOutputValidationError,
    ToolStrategy,
)
from langchain_core.messages import AIMessage
from pydantic import BaseModel, ValidationError

from abt.infra.llm.structured_output_repair import (
    _missing_required_fields,
    minimal_structured_output_repair_message,
)


class _SingleField(BaseModel):
    summary: str


class _MultiField(BaseModel):
    summary: str
    action_items: list[str]
    confidence_score: float


def _validation_error(model: type[BaseModel], data: dict) -> ValidationError:
    try:
        model.model_validate(data)
    except ValidationError as exc:
        return exc
    raise AssertionError("expected a ValidationError")


def _langchain_error(model: type[BaseModel], data: dict) -> StructuredOutputValidationError:
    """Build the exception the way LangChain actually builds it — by letting it fail.

    Not a hand-made stand-in with the `ValidationError` in `.source`. LangChain's
    `_parse_with_schema` re-raises the `ValidationError` wrapped in a plain `ValueError`, so the real `.source` has no `.errors()`
    at all. Going through `OutputToolBinding.parse` keeps that wrapping in the test.
    """
    strategy = ToolStrategy(model)
    binding = OutputToolBinding.from_schema_spec(strategy.schema_specs[0])
    try:
        binding.parse(data)
    except Exception as exc:
        return StructuredOutputValidationError(model.__name__, exc, AIMessage(""))
    raise AssertionError("expected a parse failure")


def test_missing_required_fields_single() -> None:
    err = _validation_error(_SingleField, {})
    assert _missing_required_fields(err) == ["summary"]


def test_missing_required_fields_multiple_preserves_order_no_duplicates() -> None:
    err = _validation_error(_MultiField, {})
    assert _missing_required_fields(err) == ["summary", "action_items", "confidence_score"]


def test_missing_required_fields_uses_full_dotted_path_for_nested_submodels() -> None:
    """`loc` for a missing field on a nested submodel is `("address", "zipcode")` — the outer
    `address` object WAS provided, only its inner `zipcode` is missing. Reporting just
    "address" would tell the model to add a field it already added."""

    class Address(BaseModel):
        zipcode: str

    class Outer(BaseModel):
        name: str
        address: Address

    err = _validation_error(Outer, {"name": "x", "address": {}})
    assert _missing_required_fields(err) == ["address.zipcode"]


def test_missing_required_fields_empty_when_source_is_not_a_validation_error() -> None:
    assert _missing_required_fields(RuntimeError("boom")) == []
    assert _missing_required_fields(None) == []
    assert _missing_required_fields("not an exception at all") == []


def test_missing_required_fields_returns_empty_not_partial_on_mixed_error_types() -> None:
    """A wrong-type error alongside a missing field must fall back entirely — a partial
    'missing field: X' message would hide the fact that `count` also needs fixing."""

    class Mixed(BaseModel):
        summary: str
        count: int

    err = _validation_error(Mixed, {"count": "not-an-int"})
    assert _missing_required_fields(err) == []


def test_minimal_repair_message_names_the_missing_field() -> None:
    message = minimal_structured_output_repair_message(_langchain_error(_SingleField, {}))
    assert "summary" in message
    assert "Missing required field(s)" in message
    # Must not contain the verbose default boilerplate this is replacing.
    assert "Please fix your mistakes" not in message


def test_minimal_repair_message_names_all_missing_fields() -> None:
    message = minimal_structured_output_repair_message(_langchain_error(_MultiField, {}))
    assert message.startswith("Missing required field(s):")
    assert "summary" in message
    assert "action_items" in message
    assert "confidence_score" in message
    # Without the assertion above, the generic fallback also happens to contain every field
    # name (pydantic lists them), so only the check above proves the specific message is used.
    assert "Please fix your mistakes" not in message


def test_minimal_repair_message_falls_back_to_generic_for_wrong_type_errors() -> None:
    """A type error needs the model to see the real message, not a field-name list — this
    must not silently produce a misleadingly-narrow 'just add this field' message."""

    class Mixed(BaseModel):
        summary: str
        count: int

    message = minimal_structured_output_repair_message(_langchain_error(Mixed, {"summary": "ok", "count": "x"}))
    assert "Please fix your mistakes" in message
    assert "count" in message


def test_minimal_repair_message_falls_back_when_source_has_no_errors_method() -> None:
    exc = StructuredOutputValidationError("X", RuntimeError("weird failure"), AIMessage(""))
    message = minimal_structured_output_repair_message(exc)
    assert "Please fix your mistakes" in message
    assert "weird failure" in message


def test_minimal_repair_message_falls_back_when_exception_has_no_source_attribute() -> None:
    """Defensive: if LangChain's exception shape ever changes and `.source` disappears,
    this must degrade to the generic message, not raise."""
    plain_exc = RuntimeError("no .source here")
    message = minimal_structured_output_repair_message(plain_exc)
    assert "Please fix your mistakes" in message
    assert "no .source here" in message


def test_langchain_wraps_the_validation_error_one_level_down() -> None:
    """Pins the exception shape the whole module depends on.

    If LangChain ever stops wrapping and puts the `ValidationError` directly in `.source`, the
    `__cause__` walk still finds it — but this test failing is the signal to simplify, and it
    failing the other way is the signal that the walk got deeper.
    """
    exc = _langchain_error(_SingleField, {})
    assert isinstance(exc.source, ValueError)
    assert not isinstance(exc.source, ValidationError)
    assert isinstance(exc.source.__cause__, ValidationError)
