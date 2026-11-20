"""Removal of leaked tool-call-style XML fragments from model-facing text.

Tool-call framing that reaches the thread as ordinary text is not cosmetic: in-context learning
is surface-form imitation, so a ``<invoke name="$FUNCTION_NAME">`` sitting in the prompt is an
invitation for the model to emit a tool call with that literal name (e.g. a run
whose footnote listed ``$FUNCTION_NAME`` as a tool). Stripping it at every entry point is the
cheapest of the layered defenses because it removes the trigger rather than repairing the result.

Called from every entry point where untrusted or model-generated text joins the thread: upstream
agent output, ``<source>`` payloads, ``<retrieved>`` chunks.
"""

from __future__ import annotations

import re
from functools import lru_cache

from abt.log import get_logger

logger = get_logger(__name__)

#: Known tool-call-style XML fragments observed leaking into plain model output instead of
#: being consumed as real tool-call syntax (e.g. ``<function_calls><invoke name="...">
#: ...</invoke></function_calls>``, from Anthropic's older XML-based tool-calling convention).
#: abt-core is provider-agnostic — this is a growing allowlist of concretely observed leaks,
#: not an assumption that only one provider can produce them. Add a pattern here only once it's
#: actually been seen leaking, from any provider; this must never become a generic tag-shaped
#: blocklist (see :func:`strip_leaked_tool_call_artifacts`'s docstring for why).
_KNOWN_LEAKED_TOOL_CALL_TAGS: tuple[str, ...] = (
    "<function_calls>",
    "</function_calls>",
    "</invoke>",
    "</parameter>",
    "<function_results>",
    "</function_results>",
)

#: ``<invoke>``/``<parameter>`` open tags can carry attributes (``<invoke name="x">``) — a bare
#: ``"<invoke"`` substring match would only remove the prefix and leave `` name="x">`` behind as
#: new stray text, defeating the point of stripping it, so these two need whole-tag removal
#: instead of a plain literal replace. A hand-rolled index-scanning loop was tried and reverted:
#: it took ~25 lines to reproduce what ``\\b`` (only a real ``<invoke ...>``, never
#: ``<invokeSomethingElse``) and ``[^>]*`` (stop at this tag's own closing ``>``, not run past
#: it) already guarantee, and was harder to convince yourself of at a glance than this pattern
#: is. Still two specific, known tag names — not a generic ``<\\w+[^>]*>`` blocklist.
_KNOWN_LEAKED_OPEN_TAG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<invoke\b[^>]*>"),
    re.compile(r"<parameter\b[^>]*>"),
)


@lru_cache(maxsize=64)
def _weld_boundary(field_names: tuple[str, ...]) -> re.Pattern[str] | None:
    """Build the weld boundary between two sibling field values, in any tag shape the model uses.

    The model improvises tool-call framing rather than reproducing one fixed convention, so this
    matches the closing tag and the opening tag in EITHER style independently (``<parameter
    name="...">`` or the field name itself), instead of a special case per permutation.

    The open-tag's field name must be a declared field of *this* schema in every branch, which is
    what keeps a boundary this broad safe: prose can hold ``</div><span>`` all day and never
    match. Exactly one of the two capture groups fires per match (parameter-shape or bare-tag
    shape); :func:`_split_on_weld` picks whichever is not ``None``.
    """
    if not field_names:
        return None
    alternation = "|".join(re.escape(name) for name in field_names)
    return re.compile(
        rf'</(?:parameter|{alternation})>\s*<(?:parameter\b[^>]*\bname="({alternation})"[^>]*|({alternation}))>'
    )


def hoist_leaked_tool_call_params(args: dict[str, object], *, field_names: tuple[str, ...]) -> dict[str, object] | None:
    """Re-key values welded into a sibling string by leaked tool-call framing.

    Returns the repaired args, or ``None`` when there is nothing to repair. Covers all three tag
    shapes :func:`_weld_boundary` describes: the model writes a sibling field *inside* another one
    as XML instead of as its own key. Validation then reports the field missing while its value sits
    in the payload. In the field-name and mixed shapes the model also emits the empty placeholder
    that makes the payload validate, so nothing retries and nothing warns.

    All-or-nothing per field, and only when every welded name is a real schema field that is
    either absent or holds an empty placeholder: a partial hoist would leave half the framing
    embedded, inventing a key the schema never declared is exactly the corruption the allowlist
    discipline here exists to prevent, and overwriting a field the model filled properly would
    destroy content. Anything that fails the guard is left untouched to fail as before.
    """
    repaired: dict[str, object] = {}
    filled: set[str] = set()
    changed = False
    for key, value in args.items():
        hoisted = _hoist_one(key, value, args, field_names) if isinstance(value, str) else None
        # Two fields welding the same name would have the second silently overwrite the first;
        # neither is more trustworthy, so leave the later one alone.
        if hoisted is None or any(name in filled for name in hoisted if name != key):
            # ...but a key an earlier hoist already recovered must NOT be written back to the
            # empty placeholder the model emitted alongside the weld. That placeholder is the
            # whole reason this case validated silently instead of retrying.
            if key not in filled:
                repaired[key] = value
            continue
        changed = True
        repaired.update(hoisted)
        filled.update(name for name in hoisted if name != key)
    if not changed:
        return None
    logger.warning("[TOOL_CALL_ARTIFACT] hoisted leaked tool-call framing out of a sibling field value")
    return repaired


def _is_placeholder(value: object) -> bool:
    """Whether *value* carries no content, so a hoist may overwrite it without losing anything."""
    return value is None or (isinstance(value, str | list | dict | tuple | set) and not value)


def _hoist_one(key: str, value: str, args: dict[str, object], field_names: tuple[str, ...]) -> dict[str, object] | None:
    """Return ``{key: head, welded_name: welded_value, …}``, or ``None`` if not repairable."""
    parts = _split_on_weld(value, field_names)
    if parts is None:
        return None
    head, pairs = parts[0], list(zip(parts[1::2], parts[2::2], strict=True))
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names) or key in names:
        return None
    if any(name not in field_names for name in names):
        return None
    if any(name in args and not _is_placeholder(args[name]) for name in names):
        return None
    # The INTERIOR strip here, where callers outside a weld get the trailing-only one: a value
    # that just split on a weld boundary is known-contaminated, so a tag in its middle is
    # evidence, not ambiguity. That asymmetry is deliberate — see
    # :func:`strip_trailing_tool_call_artifacts` for the case it protects.
    hoisted: dict[str, object] = {key: strip_leaked_tool_call_artifacts(head, field_names=field_names).strip()}
    for name, welded in pairs:
        hoisted[name] = strip_leaked_tool_call_artifacts(welded, field_names=field_names).strip()
    return hoisted


def _split_on_weld(value: str, field_names: tuple[str, ...]) -> list[str] | None:
    """Split *value* into ``[head, name, value, name, value, …]`` on the weld boundary, else ``None``.

    A manual scan, not ``re.split``: :func:`_weld_boundary` carries two alternative capture
    groups (one per open-tag shape) so it can match either in the same pass, and ``split`` would
    append BOTH groups per match — one always ``None`` — into the result, breaking the
    ``[head, name, value, …]`` shape :func:`_hoist_one` relies on. Picking ``group(1) or
    group(2)`` here keeps that shape regardless of which side matched.
    """
    pattern = _weld_boundary(field_names)
    if pattern is None:
        return None
    parts: list[str] = []
    pos = 0
    for match in pattern.finditer(value):
        name = match.group(1) or match.group(2)
        assert name is not None  # exactly one alternative in _weld_boundary always captures
        parts.append(value[pos : match.start()])
        parts.append(name)
        pos = match.end()
    if not parts:
        return None
    parts.append(value[pos:])
    return parts


#: Trailing-only counterparts of the open-tag patterns above, for :func:`strip_trailing_tool_call_artifacts`.
_TRAILING_OPEN_TAG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<invoke\b[^>]*>\s*$"),
    re.compile(r"<parameter\b[^>]*>\s*$"),
)


def strip_trailing_tool_call_artifacts(value: str, *, field_names: tuple[str, ...]) -> str:
    """Remove leaked framing from the END of *value* only, leaving its interior alone.

    Narrower than :func:`strip_leaked_tool_call_artifacts` on purpose, and the difference is not
    cosmetic. Inside a value, ``</parameter>`` is ambiguous — an agent writing *about* tool-call
    syntax ("the model emitted a stray ``</parameter>`` tag") produces the same bytes as a leak,
    and rewriting that agent's sentence is a worse failure than leaving a tag in. At the very
    end, after the last real character, it is framing: prose does not stop mid-sentence to close
    a tag it never opened. Observed on a ``summary`` ending ``…the table name.</summary>\\n</invoke>``.

    Interior framing is not ignored — where it sits *between* two field values it carries a
    sibling to recover, which :func:`hoist_leaked_tool_call_params` handles instead.
    """
    literals = _KNOWN_LEAKED_TOOL_CALL_TAGS + tuple(f"</{name}>" for name in field_names)
    stripped = value
    while True:
        candidate = stripped.rstrip()
        for literal in literals:
            if candidate.endswith(literal):
                candidate = candidate[: -len(literal)]
                break
        else:
            for pattern in _TRAILING_OPEN_TAG_PATTERNS:
                new = pattern.sub("", candidate)
                if new != candidate:
                    candidate = new
                    break
            else:
                # Nothing matched this pass; the only change left is the rstrip, which we keep
                # only if a real removal already happened (checked by the caller).
                return stripped
        stripped = candidate


def strip_leaked_tool_call_artifacts(value: str, *, field_names: tuple[str, ...] = ()) -> str:
    """Remove known leaked tool-call-style XML fragments from model-generated text.

    A closing tag can match the schema's own field name (``</summary>``, for a field named
    ``summary``) when the model echoes ``<invoke>``/``<parameter>`` framing with the real
    field name in place of ``parameter``. *field_names* narrows the strip to ``</field_name>`` for fields that
    actually exist on this output, on top of the fixed, provider-agnostic tags above.

    Deliberately an allowlist of known patterns, not a ``</\\w+>``-shaped blocklist: a blocklist
    has better recall against novel leaked tags, but would also strip a support ticket quoting
    ``</div>``, or a bug report pasting a stack trace with tag-shaped text. Narrow and safe over
    broad and corrupting.
    """
    literal_patterns = _KNOWN_LEAKED_TOOL_CALL_TAGS + tuple(f"</{name}>" for name in field_names)
    stripped = value
    for pattern in literal_patterns:
        if pattern in stripped:
            stripped = stripped.replace(pattern, "")
    for open_tag in _KNOWN_LEAKED_OPEN_TAG_PATTERNS:
        stripped = open_tag.sub("", stripped)
    if stripped != value:
        # INFO, not DEBUG: this only ever fires when a leaked artifact is actually found and
        # removed — rare by definition, worth surfacing so a novel pattern can be added deliberately.
        logger.info("Stripped leaked tool-call artifact(s) from model-facing text")
    return stripped
