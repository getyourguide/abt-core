"""Parse model text as JSON; validate agent output contracts with Pydantic.

The ``json_schema`` check (:mod:`abt.evaluation.checks`) validates with :mod:`jsonschema` instead.
"""

from __future__ import annotations

import json
import re
from typing import Any

import orjson
from pydantic import BaseModel, ValidationError


def parse_model_output_json(text: str) -> Any:
    """Parse JSON from *text* (plain, fenced `` ```json `` block, or substring from first ``{``)."""
    s = text.strip()
    if not s:
        raise json.JSONDecodeError("empty response", "", 0)
    try:
        return orjson.loads(s)
    except orjson.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", s, re.IGNORECASE)
    if m:
        inner = m.group(1).strip()
        try:
            return orjson.loads(inner)
        except orjson.JSONDecodeError:
            pass
    i = s.find("{")
    if i >= 0:
        try:
            return json.JSONDecoder().raw_decode(s, i)[0]
        except json.JSONDecodeError:
            pass
    raise json.JSONDecodeError("Could not parse JSON from response", s, 0)


def validate_model_text_against_contract(
    text: str,
    model_cls: type[BaseModel],
) -> tuple[BaseModel | None, str | None]:
    """Parse *text* as JSON and validate with *model_cls*.

    Returns ``(instance, None)`` on success, or ``(None, error_message)`` on failure.
    """
    try:
        parsed = parse_model_output_json(text)
    except json.JSONDecodeError as exc:
        return None, f"Response is not valid JSON: {exc}"
    try:
        return model_cls.model_validate(parsed), None
    except ValidationError as exc:
        errors = "; ".join(f"{'.'.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in exc.errors())
        return None, f"Contract validation failed ({model_cls.__name__}): {errors}"


__all__ = [
    "parse_model_output_json",
    "validate_model_text_against_contract",
]
