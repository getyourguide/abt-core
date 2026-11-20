"""Lossless shape coercion of ``output_schema`` tool-call args, before validation sees them.

A model with the right content but the wrong container still costs a full retry turn: an
envelope around the whole payload, a list field handed a bare string, or a sibling field welded
into another one by leaked tool-call framing (in both the ``<parameter name="x">`` and the
``</summary><action_items>`` tag shapes). Repairing those is lossless, unlike
defaulting a field the model never wrote — see
:mod:`abt.infra.llm.structured_output_repair` for why that one deliberately still retries.

A Pydantic validator rather than a ``wrap_tool_call`` middleware because an ``output_schema``
tool never reaches ``ToolNode``: LangChain parses it in the *model* node
(``langchain.agents.factory._handle_model_output`` -> ``OutputToolBinding.parse``), underneath
the innermost ``wrap_model_call`` handler. A ``mode="before"`` validator is the one point inside
``parse``, and holds for every output strategy.
"""

from __future__ import annotations

import json
from functools import lru_cache
from types import UnionType
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, create_model, model_validator

from abt.infra.tool_call_artifacts import (
    hoist_leaked_tool_call_params,
    strip_leaked_tool_call_artifacts,
    strip_trailing_tool_call_artifacts,
)
from abt.log import get_logger

logger = get_logger(__name__)

#: Envelope keys a model wraps the whole argument object in. Both are tool-calling vocabulary it
#: has seen in schemas, not arbitrary nesting — which is what makes unwrapping a closed-set
#: repair rather than a general "flatten any single-key dict" rule.
_ENVELOPE_KEYS = ("parameters", "arguments")


def _is_list_field(annotation: Any) -> bool:
    """Whether *annotation* is ``list[...]``, or a union wrapping one."""
    origin = get_origin(annotation)
    if origin is list:
        return True
    if origin in (Union, UnionType):
        return any(_is_list_field(arg) for arg in get_args(annotation))
    return False


def _accepts_str(annotation: Any) -> bool:
    """Whether a plain string is already valid for *annotation*."""
    if annotation is str or annotation is Any:
        return True
    if get_origin(annotation) in (Union, UnionType):
        return any(_accepts_str(arg) for arg in get_args(annotation))
    return False


def _next_tag(value: str, pos: int) -> tuple[str, int] | None:
    """Return ``(name, content_start)`` for the ``<name>`` open tag starting at *pos*, or ``None``."""
    if pos >= len(value) or value[pos] != "<":
        return None
    end = value.find(">", pos)
    if end == -1:
        return None
    name = value[pos + 1 : end]
    if not name or name != name.strip() or "<" in name or "/" in name:
        return None
    return name, end + 1


def _next_tagged_item(value: str, pos: int, tag_name: str) -> tuple[str, int] | None:
    """Return ``(item, next_pos)`` for one ``<tag_name>...</tag_name>`` at *pos*, or ``None``."""
    tag = _next_tag(value, pos)
    if tag is None or tag[0] != tag_name:
        return None
    _, content_start = tag
    closing = f"</{tag_name}>"
    end = value.find(closing, content_start)
    if end == -1:
        return None
    return value[content_start:end].strip(), end + len(closing)


def _split_repeated_tag_list(value: str) -> list[str] | None:
    """Split ``<item>a</item><item>b</item>`` framing into ``["a", "b"]``.

    Requires at least two identical tag pairs covering the whole string — no leftover prose, no
    mismatched tag names. A single pair is ambiguous (may be real content) and is left alone.
    """
    first_tag = _next_tag(value.strip(), 0)
    if first_tag is None:
        return None
    tag_name = first_tag[0]
    items: list[str] = []
    pos = 0
    while pos < len(value):
        if value[pos].isspace():
            pos += 1
            continue
        found = _next_tagged_item(value, pos, tag_name)
        if found is None:
            return None
        item, pos = found
        items.append(item)
    return items if len(items) >= 2 else None


def _coerce_to_list(value: str) -> list[Any]:
    """Turn a string standing in for a list field into the list it was meant to be.

    Order matters. A list serialized *as JSON text* (``'["a", "b"]'``) must be parsed — wrapping
    would collapse three items into one holding raw JSON. Repeated ``<item>...</item>`` tags
    (see :func:`_split_repeated_tag_list`) must be split into their items for the same reason. A
    single item written as prose (``'File a ticket for it'``) is neither, and must be wrapped.
    """
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        pass
    else:
        # Only a JSON *array* is evidence of a serialized list. The JSON text ``5`` parses fine
        # as an int and is one item, not a one-element list of digits.
        if isinstance(parsed, list):
            return parsed
    tag_items = _split_repeated_tag_list(value)
    if tag_items is not None:
        return tag_items
    return [value]


def _unwrapped_envelope(data: dict[str, Any], fields: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Return ``(envelope_key, inner_args)`` when *data* is an envelope, else ``None``.

    Guarded on all of: exactly one key, that key is an envelope name, the schema has no field of
    that name (a schema legitimately declaring ``parameters`` keeps it), the value is a dict, and
    that dict carries at least one real field. Anything less would destroy a valid single-field
    payload.
    """
    if len(data) != 1:
        return None
    key = next(iter(data))
    if key not in _ENVELOPE_KEYS or key in fields:
        return None
    inner = data[key]
    if not isinstance(inner, dict) or not any(name in fields for name in inner):
        return None
    return key, inner


def _repair_args(data: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Return *data* with envelope, leaked-framing and list-container mistakes corrected.

    Order matters throughout: unwrap before hoisting (the fields to hoist onto are inside the
    envelope), hoist before stripping (the hoist needs the framing it splits on to still be
    there), and strip before coercing (a stripped value can itself be JSON text for a list).
    """
    envelope = _unwrapped_envelope(data, fields)
    if envelope is not None:
        logger.warning("[OUTPUT_SCHEMA_REPAIR] unwrapped %r envelope around the tool-call args", envelope[0])
        data = envelope[1]

    names = tuple(fields)
    hoisted = hoist_leaked_tool_call_params(data, field_names=names)
    if hoisted is not None:
        data = hoisted

    repaired: dict[str, Any] = {}
    for name, value in data.items():
        field = fields.get(name)
        annotation = field.annotation if field is not None else None
        if isinstance(value, str):
            value = _stripped(name, value, names)
        if isinstance(value, str) and _is_list_field(annotation) and not _accepts_str(annotation):
            logger.warning("[OUTPUT_SCHEMA_REPAIR] coerced field %r from str to list", name)
            repaired[name] = _coerce_to_list(value)
        else:
            repaired[name] = value
    _warn_on_unrepaired_framing(repaired, names)
    return repaired


def _warn_on_unrepaired_framing(data: dict[str, Any], field_names: tuple[str, ...]) -> None:
    """Log when a value still carries tag-shaped leaked framing nothing above could resolve.

    A payload with leaked framing still *validates*, so nothing else in the running system reports
    it. This is a detector, not a repair: every hoist/strip guard above acts only when it can prove
    the fix is safe (declared field, empty placeholder, boundary at the true end), so whatever a
    guard rejects survives to here unmodified. Guessing a new tag shape and repairing it is a
    separate risk from recognizing that something leaked, so this only logs.
    """
    for name, value in data.items():
        if not isinstance(value, str):
            continue
        if strip_leaked_tool_call_artifacts(value, field_names=field_names) != value:
            logger.warning(
                "[OUTPUT_SCHEMA_REPAIR] field %r still contains leaked tool-call-style framing "
                "after every known repair ran. The payload validated anyway, so this shipped — "
                "a repair guard likely rejected it (undeclared tag name, target field already "
                "held content, self-weld). If this recurs, it's evidence of a new leak shape "
                "worth its own fix.",
                name,
            )


def _stripped(name: str, value: str, field_names: tuple[str, ...]) -> str:
    """Remove leaked framing the hoist had nothing to re-key, e.g. a trailing ``</summary></invoke>``.

    The hoist only fires on framing *between* two field values. Trailing framing has no sibling
    to recover, so it validates fine and ships the raw tags to whoever reads the field — seen in
    production on a ``summary`` ending ``…supplies the table name.</summary>\\n</invoke>``.
    Trailing-only, not the interior strip used on thread text: see
    :func:`strip_trailing_tool_call_artifacts` for why rewriting a value's middle is the more
    expensive mistake here.
    """
    cleaned = strip_trailing_tool_call_artifacts(value, field_names=field_names)
    if cleaned == value:
        return value
    logger.warning("[OUTPUT_SCHEMA_REPAIR] stripped leaked tool-call framing from field %r", name)
    return cleaned.strip()


@lru_cache(maxsize=64)
def with_arg_shape_repair(model: type[BaseModel]) -> type[BaseModel]:
    """Return *model* with a ``mode="before"`` validator that fixes mis-packed args.

    A subclass rather than a mutation: *model* may be a user-authored contract used elsewhere in
    the process. It keeps ``__name__`` (that name IS the tool name the model calls) and
    ``__module__``, so nothing downstream can tell the difference. Cached so repeated agent
    builds — one per dispatch under ``abt watch`` — reuse one class.
    """
    fields = model.model_fields

    def _repair(data: Any) -> Any:
        # A non-dict is not a mis-packing this can reason about — Pydantic's error for it beats
        # anything guessed here.
        return _repair_args(data, fields) if isinstance(data, dict) else data

    validators = {"_abt_repair_arg_shape": model_validator(mode="before")(_repair)}
    return create_model(
        model.__name__,
        __base__=model,
        __doc__=model.__doc__,
        __module__=model.__module__,
        __validators__=validators,  # type: ignore[arg-type]
    )


__all__ = ["with_arg_shape_repair"]
