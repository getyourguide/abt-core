"""Cheaper retry message for `output_schema` structured-output validation failures.

LangChain's `ToolStrategy` default (`handle_errors=True`) retries a failed structured-output
tool call with a message containing the full raw exception text plus a generic
"Please fix your mistakes." — for the common case (one or more required fields simply missing
from the call), that's a wall of noise the model has to re-parse to figure out what actually
needs fixing. This module supplies `ToolStrategy(schema, handle_errors=minimal_structured_output_repair_message)`
instead: for a missing-field error it says exactly which fields are missing and nothing else;
for anything else (wrong type, multiple structured outputs, etc.) it falls back to a message
in the same spirit as the default, since those cases need more context than a field list to fix.

Deliberately NOT auto-filling the missing field and skipping the retry entirely (the other
option considered for this class of waste) — silently shipping `summary=""` into a real
user-facing message converts a loud, recoverable error into a quiet, wrong answer, and
"missing field" often means the model genuinely has nothing to say there. This module still
retries every time; it only makes the retry turn cheaper.
"""

from __future__ import annotations

from typing import Any


def minimal_structured_output_repair_message(exception: Exception) -> str:
    """Build the `ToolStrategy(handle_errors=...)` retry message for a structured-output failure.

    ``exception`` is LangChain's `StructuredOutputValidationError` — ``.source`` is the
    underlying parse failure (a Pydantic `ValidationError` when the schema is a Pydantic
    model). If every error in it is a missing required field, name them directly; any other
    error shape (wrong type, extra/invalid value, or a `.source` with no structured `.errors()`
    at all — e.g. a non-Pydantic schema) falls back to the generic "please fix" message, since
    summarizing those precisely enough to be safe isn't as simple as reading off field names.
    """
    missing_fields = _missing_required_fields(getattr(exception, "source", None))
    if missing_fields:
        fields = ", ".join(missing_fields)
        return (
            f"Missing required field(s): {fields}. Call the tool again with every required "
            "field filled in — the other fields were fine, don't change them."
        )
    return f"Error: {exception}\nPlease fix your mistakes."


#: Depth bound on the ``__cause__`` walk below. Two levels is what LangChain actually produces;
#: the bound is only there so a self-referential chain can't spin.
_MAX_CAUSE_DEPTH = 5


def _pydantic_errors(source: Any) -> list[Any]:
    """Return the Pydantic ``errors()`` from *source* or its ``__cause__`` chain, else ``[]``.

    The chain walk is required: LangChain does not hand over the ``ValidationError``.
    ``structured_output._parse_with_schema`` catches it and re-raises ``ValueError(f"Failed to parse data to {name}: {e}") from e``, which ``factory``
    then wraps as the ``StructuredOutputValidationError`` whose ``.source`` this receives. So the
    only thing with ``.errors()`` sits one ``__cause__`` down. Reading ``.source`` alone makes
    this module a silent no-op, and a test that builds the exception by hand cannot catch that,
    so tests must let LangChain raise it.
    """
    candidate = source
    for _ in range(_MAX_CAUSE_DEPTH):
        if candidate is None:
            return []
        errors_method = getattr(candidate, "errors", None)
        if callable(errors_method):
            try:
                errors = errors_method()
            except Exception:
                errors = None
            if errors:
                return list(errors)
        candidate = getattr(candidate, "__cause__", None)
    return []


def _missing_required_fields(source: Any) -> list[str]:
    """Return the dotted field paths from a Pydantic `ValidationError`'s `errors()` that are
    missing entirely — `[]`, not a partial list, if any error is a different kind (a
    wrong-type/invalid-value error needs the model to see the actual message, not just a
    field name) or if `source` isn't a Pydantic `ValidationError` at all.

    The full path (``"address.zipcode"``), not just ``loc[0]`` (``"address"``): for a missing
    field on a nested submodel, ``loc`` is ``("address", "zipcode")`` — the outer ``address``
    object WAS provided, only its inner ``zipcode`` is missing. Reporting just ``"address"``
    would tell the model to add a field it already added, instead of the one it actually needs
    to fill in.
    """
    errors = _pydantic_errors(source)
    if not errors:
        return []
    fields: list[str] = []
    for error in errors:
        if not isinstance(error, dict) or error.get("type") != "missing":
            return []
        loc = error.get("loc") or ()
        if not loc:
            return []
        fields.append(".".join(str(part) for part in loc))
    # dict.fromkeys: dedupe while preserving first-seen order (a field can appear more than
    # once in errors() for a union/discriminated schema).
    return list(dict.fromkeys(fields))
