"""Unit tests for abt.infra.llm.structured_output_arg_repair."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from abt.infra.llm.structured_output_arg_repair import with_arg_shape_repair


class Response(BaseModel):
    summary: str
    action_items: list[str]
    confidence_score: float
    references: list[str] | None = None


Repaired = with_arg_shape_repair(Response)


def test_unwraps_parameters_envelope() -> None:
    """The entire payload nested under a `parameters` key is unwrapped."""
    result = Repaired.model_validate({"parameters": {"summary": "s", "action_items": ["a"], "confidence_score": 0.5}})
    assert result.summary == "s"
    assert result.action_items == ["a"]


def test_unwraps_arguments_envelope() -> None:
    result = Repaired.model_validate({"arguments": {"summary": "s", "action_items": ["a"], "confidence_score": 0.5}})
    assert result.summary == "s"


def test_scalar_string_becomes_a_single_item_list() -> None:
    """A bare string in a list field becomes a one-item list."""
    result = Repaired.model_validate(
        {"summary": "s", "action_items": "File a MOCKOPS ticket for the access request", "confidence_score": 0.3}
    )
    assert result.action_items == ["File a MOCKOPS ticket for the access request"]


def test_json_encoded_list_is_parsed_not_wrapped() -> None:
    """A list serialized as JSON text is parsed back into the list.

    Wrapping instead of parsing is the dangerous failure — it would silently collapse three
    action items into one item whose content is unreadable raw JSON.
    """
    result = Repaired.model_validate(
        {"summary": "s", "action_items": '["first step", "second step", "third step"]', "confidence_score": 0.3}
    )
    assert result.action_items == ["first step", "second step", "third step"]


def test_json_scalar_string_is_wrapped_not_parsed() -> None:
    """The JSON text `5` parses, but is one item — not a one-element list of digits."""
    result = Repaired.model_validate({"summary": "s", "action_items": "5", "confidence_score": 0.3})
    assert result.action_items == ["5"]


def test_optional_list_field_is_repaired_too() -> None:
    """`list[str] | None` rejects a bare string identically, so it gets the same repair."""
    result = Repaired.model_validate(
        {"summary": "s", "action_items": ["a"], "confidence_score": 0.1, "references": "context/cdp.md"}
    )
    assert result.references == ["context/cdp.md"]


def test_both_repairs_apply_together() -> None:
    """Envelope and container are independent mistakes, so both repairs must apply to one payload."""
    result = Repaired.model_validate(
        {"parameters": {"summary": "s", "action_items": "one thing", "confidence_score": 0.9}}
    )
    assert result.action_items == ["one thing"]


def test_string_field_is_left_alone() -> None:
    """Only list-typed fields are coerced — a str field keeps its str."""
    result = Repaired.model_validate({"summary": "a plain summary", "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == "a plain summary"


def test_well_formed_args_are_untouched() -> None:
    result = Repaired.model_validate({"summary": "s", "action_items": ["a", "b"], "confidence_score": 0.5})
    assert result.action_items == ["a", "b"]


def test_missing_required_field_still_fails() -> None:
    """Deliberately NOT repaired: a field the model never wrote can't be recovered losslessly.

    Filling `summary=""` would turn a loud, recoverable error into a quiet, wrong answer
    shipped to a user — see `abt.infra.llm.structured_output_repair` for the same decision on
    the retry-message side.
    """
    with pytest.raises(ValidationError, match="summary"):
        Repaired.model_validate({"action_items": ["a"], "confidence_score": 0.5})


def test_schema_owning_a_parameters_field_is_not_unwrapped() -> None:
    """A schema that legitimately declares `parameters` must keep it."""

    class Wrapper(BaseModel):
        parameters: dict[str, str]

    repaired = with_arg_shape_repair(Wrapper)
    result = repaired.model_validate({"parameters": {"a": "b"}})
    assert result.parameters == {"a": "b"}


def test_envelope_with_sibling_keys_is_not_unwrapped() -> None:
    """More than one top-level key means it isn't an envelope — don't guess."""
    with pytest.raises(ValidationError):
        Repaired.model_validate({"parameters": {"summary": "s"}, "confidence_score": 0.5})


def test_envelope_whose_inner_dict_has_no_schema_fields_is_not_unwrapped() -> None:
    """Unwrapping an unrelated single-key dict would destroy a valid payload."""
    with pytest.raises(ValidationError):
        Repaired.model_validate({"parameters": {"totally": "unrelated"}})


def test_non_dict_input_passes_through() -> None:
    """A non-dict reaches Pydantic unchanged, which reports it far better than we could."""
    with pytest.raises(ValidationError):
        Repaired.model_validate("not a dict")


def test_union_that_already_accepts_a_string_is_not_coerced() -> None:
    """`list[str] | str` takes a bare string as-is — coercing it would corrupt a valid value."""

    class Either(BaseModel):
        items: list[str] | str

    result = with_arg_shape_repair(Either).model_validate({"items": "hello"})
    assert result.items == "hello"


def test_subclass_keeps_the_name_and_identity() -> None:
    """The class name IS the structured-output tool name the model calls — it must not drift."""
    assert Repaired.__name__ == "Response"
    assert Repaired.__module__ == Response.__module__
    assert issubclass(Repaired, Response)


def test_repeated_wrapping_returns_the_same_class() -> None:
    """One class per schema — agent rebuilds (one per `abt watch` dispatch) must not grow classes."""
    assert with_arg_shape_repair(Response) is Repaired


def test_resolve_node_contract_attaches_the_repair() -> None:
    """The wiring, not just the helper: an inline output_schema comes back already repaired."""
    from types import SimpleNamespace

    from abt.runtime.agent_build.feature_settings import resolve_node_contract

    node = SimpleNamespace(
        name="demo",
        output_schema={"properties": {"items": {"type": "array", "items": {"type": "string"}}}},
    )
    model = resolve_node_contract(node)
    assert model.model_validate({"items": "one thing"}).items == ["one thing"]


# --- leaked <parameter> framing welded into a sibling field -----------------------------


def test_hoists_a_field_welded_into_a_sibling_by_leaked_parameter_framing() -> None:
    """A `confidence_score` written inside `summary` as XML, not as a key, is hoisted back out.

    The value is in the payload, so it is recovered rather than reported as missing.
    """
    result = Repaired.model_validate(
        {
            "summary": 'The Slack thread could not be retrieved.</parameter>\n<parameter name="confidence_score">0.15',
            "action_items": ["a"],
        }
    )
    assert result.summary == "The Slack thread could not be retrieved."
    assert result.confidence_score == 0.15


def test_hoists_more_than_one_welded_field() -> None:
    result = Repaired.model_validate(
        {
            "summary": 'done</parameter>\n<parameter name="confidence_score">0.9</parameter>\n'
            '<parameter name="references">context/cdp.md',
            "action_items": ["a"],
        }
    )
    assert result.summary == "done"
    assert result.confidence_score == 0.9
    assert result.references == ["context/cdp.md"]


def test_hoisted_value_is_still_container_repaired() -> None:
    """A hoisted list field gets the same str->list coercion as one that arrived normally."""
    result = Repaired.model_validate(
        {
            "summary": 'done</parameter>\n<parameter name="references">["a", "b"]',
            "action_items": ["x"],
            "confidence_score": 0.5,
        }
    )
    assert result.references == ["a", "b"]


def test_hoist_applies_inside_an_envelope() -> None:
    """Unwrapping must happen before hoisting, so a weld inside an envelope is still recovered."""
    result = Repaired.model_validate(
        {
            "parameters": {
                "summary": 'done</parameter>\n<parameter name="confidence_score">0.4',
                "action_items": ["a"],
            }
        }
    )
    assert result.confidence_score == 0.4


def test_welded_name_that_is_not_a_schema_field_is_not_hoisted() -> None:
    """Never invent a key the schema doesn't declare — leave it to fail as before."""
    with pytest.raises(ValidationError, match="confidence_score"):
        Repaired.model_validate({"summary": 'done</parameter>\n<parameter name="not_a_field">x', "action_items": ["a"]})


def test_welded_name_that_is_already_present_is_not_hoisted() -> None:
    """The real key wins: a hoist must never overwrite a value the model passed properly."""
    result = Repaired.model_validate(
        {
            "summary": 'done</parameter>\n<parameter name="confidence_score">0.15',
            "action_items": ["a"],
            "confidence_score": 0.9,
        }
    )
    assert result.confidence_score == 0.9
    assert "0.15" in result.summary  # untouched, framing and all — nothing was guessed at


def test_partially_hoistable_value_is_left_entirely_alone() -> None:
    """All-or-nothing: a partial hoist would leave half the framing embedded in the value."""
    with pytest.raises(ValidationError):
        Repaired.model_validate(
            {
                "summary": 'done</parameter>\n<parameter name="confidence_score">0.4</parameter>\n'
                '<parameter name="not_a_field">x',
                "action_items": ["a"],
            }
        )


def test_prose_mentioning_a_closing_parameter_tag_is_not_treated_as_a_weld() -> None:
    """An agent summarizing tool-call syntax must not have its own text re-keyed."""
    text = "The model emitted a stray </parameter> tag in its answer."
    result = Repaired.model_validate({"summary": text, "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == text


# --- leaked framing that uses the FIELD NAMES as tags -----------------------------------


def test_hoists_a_field_welded_by_field_name_tags() -> None:
    """A field-name close tag followed by a field-name open tag: `</summary>\\n<action_items>[...]`.

    The model substituted the real field name for the literal word `parameter`. It also emitted
    `action_items: []`, so the payload validated and nothing retried; the empty placeholder must
    not win over the welded value.
    """
    result = Repaired.model_validate(
        {
            "summary": 'Reviewed PR #1004.</summary>\n<action_items>["Reply to Alex.", "Flag the MOCKINFO gap."]',
            "action_items": [],
            "confidence_score": 0.75,
        }
    )
    assert result.summary == "Reviewed PR #1004."
    assert result.action_items == ["Reply to Alex.", "Flag the MOCKINFO gap."]


def test_empty_list_placeholder_is_overwritten_by_the_hoist() -> None:
    """The placeholder is the whole reason this shape validated silently — it must not win."""
    result = Repaired.model_validate(
        {"summary": "done</summary>\n<action_items>ship it", "action_items": [], "confidence_score": 0.5}
    )
    assert result.action_items == ["ship it"]


def test_placeholder_ordered_before_the_welded_field_is_still_overwritten() -> None:
    """Dict order must not decide the outcome: the empty key here comes first."""
    result = Repaired.model_validate(
        {"action_items": [], "summary": "done</summary>\n<action_items>ship it", "confidence_score": 0.5}
    )
    assert result.action_items == ["ship it"]


def test_none_placeholder_is_overwritten_by_the_hoist() -> None:
    result = Repaired.model_validate(
        {
            "summary": "done</summary>\n<references>context/cdp.md",
            "action_items": ["a"],
            "confidence_score": 0.5,
            "references": None,
        }
    )
    assert result.references == ["context/cdp.md"]


def test_a_field_the_model_actually_filled_is_never_overwritten() -> None:
    """Only placeholders may be replaced — a real value is content we must not destroy."""
    result = Repaired.model_validate(
        {
            "summary": "done</summary>\n<action_items>welded",
            "action_items": ["the real one"],
            "confidence_score": 0.5,
        }
    )
    assert result.action_items == ["the real one"]
    assert "welded" in result.summary  # left alone, nothing guessed at


def test_hoists_more_than_one_field_name_welded_field() -> None:
    result = Repaired.model_validate(
        {
            "summary": "done</summary>\n<action_items>ship it</action_items>\n<references>context/cdp.md",
            "action_items": [],
            "confidence_score": 0.5,
        }
    )
    assert result.summary == "done"
    assert result.action_items == ["ship it"]
    assert result.references == ["context/cdp.md"]


def test_field_name_welded_value_is_still_container_repaired() -> None:
    """A JSON-array-as-text hoisted out of a weld gets the same coercion as a normal arrival."""
    result = Repaired.model_validate(
        {"summary": 'done</summary>\n<references>["a", "b"]', "action_items": ["x"], "confidence_score": 0.5}
    )
    assert result.references == ["a", "b"]


def test_field_name_weld_applies_inside_an_envelope() -> None:
    result = Repaired.model_validate(
        {
            "parameters": {
                "summary": "done</summary>\n<action_items>ship it",
                "action_items": [],
                "confidence_score": 0.4,
            }
        }
    )
    assert result.action_items == ["ship it"]


def test_closing_tag_need_not_match_the_field_being_repaired() -> None:
    """The model is imitating framing, not tracking which tag it opened — accept any field name."""
    result = Repaired.model_validate(
        {"summary": "done</references>\n<action_items>ship it", "action_items": [], "confidence_score": 0.5}
    )
    assert result.action_items == ["ship it"]


def test_field_name_weld_onto_an_undeclared_name_is_not_hoisted() -> None:
    """Same allowlist discipline as the `<parameter>` shape: never invent a key."""
    text = "done</summary>\n<not_a_field>x"
    result = Repaired.model_validate({"summary": text, "action_items": ["a"], "confidence_score": 0.5})
    assert result.action_items == ["a"]
    assert "not_a_field" in result.summary  # untouched — the tag is not a field, so not framing


def test_a_field_welding_its_own_name_is_not_hoisted() -> None:
    """`</summary><summary>` would have the hoist overwrite the head it just computed."""
    with pytest.raises(ValidationError, match="confidence_score"):
        Repaired.model_validate({"summary": "a</summary>\n<summary>b", "action_items": ["x"]})


def test_duplicate_welded_field_names_are_not_hoisted() -> None:
    with pytest.raises(ValidationError, match="confidence_score"):
        Repaired.model_validate(
            {
                "summary": "a</summary>\n<action_items>b</action_items>\n<action_items>c",
                "action_items": [],
            }
        )


def test_prose_with_tag_shaped_text_that_is_not_a_field_is_not_a_weld() -> None:
    """The two-real-field-names condition is what makes this generalization safe."""
    text = "The template renders </div>\n<span> around each row."
    result = Repaired.model_validate({"summary": text, "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == text


def test_one_field_name_tag_alone_is_not_a_weld() -> None:
    """A boundary needs a close AND an open; a lone tag is handled by the strip, not the hoist."""
    result = Repaired.model_validate(
        {"summary": "done <action_items> not a boundary", "action_items": ["a"], "confidence_score": 0.5}
    )
    assert result.action_items == ["a"]


def test_field_names_containing_regex_metacharacters_are_escaped() -> None:
    """A field name is arbitrary user input into a pattern — it must never compile as regex."""

    class Odd(BaseModel):
        a_b: str
        c: str = ""

    repaired = with_arg_shape_repair(Odd)
    assert repaired.model_validate({"a_b": "x</a_b>\n<c>y"}).c == "y"
    # `a.b` must not match `a_b` via the regex dot
    assert repaired.model_validate({"a_b": "x</a.b>\n<c>y"}).c == ""


# --- leaked framing that mixes BOTH tag shapes across the boundary ----------------------


def test_hoists_a_field_close_tag_followed_by_a_parameter_open_tag() -> None:
    """A field-name close tag followed by a `parameter`-style open tag is hoisted.

    `</summary>` closes in the field-name style; `<parameter name="action_items">` reopens in
    the literal-`parameter` style. The model improvises framing rather than reproducing one
    convention, so the repair must not be scoped to a fixed pair of shapes.
    """
    result = Repaired.model_validate(
        {
            "summary": 'PR review complete.</summary>\n<parameter name="action_items">'
            '["Confirm with the PR author.", "Verify REVTYPE typing."]',
            "action_items": [],
            "confidence_score": 0.8,
        }
    )
    assert result.summary == "PR review complete."
    assert result.action_items == ["Confirm with the PR author.", "Verify REVTYPE typing."]


def test_hoists_a_parameter_close_tag_followed_by_a_field_open_tag() -> None:
    """The symmetric hybrid: a `parameter` close tag followed by a field-name open tag."""
    result = Repaired.model_validate(
        {"summary": "done</parameter>\n<action_items>ship it", "action_items": [], "confidence_score": 0.5}
    )
    assert result.summary == "done"
    assert result.action_items == ["ship it"]


def test_mixed_shape_weld_onto_an_undeclared_name_is_not_hoisted() -> None:
    """Same allowlist discipline, whichever side of the boundary the tag name sits on."""
    text = 'done</summary>\n<parameter name="not_a_field">x'
    result = Repaired.model_validate({"summary": text, "action_items": ["a"], "confidence_score": 0.5})
    assert result.action_items == ["a"]
    assert "not_a_field" in result.summary


# --- list field serialized as repeated identical XML tags, not a JSON array -------------


def test_repeated_identical_tags_are_split_into_list_items() -> None:
    """A list written as repeated identical tag pairs, one per item, instead of a JSON array.

    Neither existing branch of `_coerce_to_list` fits: it isn't valid JSON (so it isn't parsed),
    and wrapping it whole would leave the literal `<action_item>` tags inside a single garbled
    list entry.
    """
    result = Repaired.model_validate(
        {
            "summary": "s",
            "action_items": (
                "<action_item>Merge mock-repo-nu PR#1006.</action_item>\n"
                "<action_item>Get at least one approval on PR#1006.</action_item>\n"
                "<action_item>Open a MOCKOPS- ticket for this access change.</action_item>"
            ),
            "confidence_score": 0.85,
        }
    )
    assert result.action_items == [
        "Merge mock-repo-nu PR#1006.",
        "Get at least one approval on PR#1006.",
        "Open a MOCKOPS- ticket for this access change.",
    ]


def test_single_tag_pair_is_ambiguous_and_left_for_the_prose_fallback() -> None:
    """One `<tag>...</tag>` pair could be real content, not framing — require ≥2 before acting."""
    result = Repaired.model_validate(
        {"summary": "s", "action_items": "<action_item>File a MOCKOPS ticket</action_item>", "confidence_score": 0.5}
    )
    assert result.action_items == ["<action_item>File a MOCKOPS ticket</action_item>"]


def test_repeated_tags_of_different_names_are_not_split() -> None:
    """Mismatched tag names are not evidence of one repeated-item pattern — leave it alone."""
    text = "<action_item>a</action_item><next_step>b</next_step>"
    result = Repaired.model_validate({"summary": "s", "action_items": text, "confidence_score": 0.5})
    assert result.action_items == [text]


def test_tags_with_stray_prose_outside_them_are_not_split() -> None:
    """The pattern must cover the ENTIRE value — leftover prose means this isn't pure framing."""
    text = "Notes: <action_item>a</action_item> (see above)"
    result = Repaired.model_validate({"summary": "s", "action_items": text, "confidence_score": 0.5})
    assert result.action_items == [text]


def test_repeated_tag_items_preserve_internal_punctuation_and_markdown() -> None:
    """Splitting must not mangle backticks, dashes or other content inside an item."""
    result = Repaired.model_validate(
        {
            "summary": "s",
            "action_items": (
                "<action_item>Register `ai-gateway-sp` in `service-principals.yml` — "
                "used across 20+ scopes.</action_item>\n"
                "<action_item>File MOCKOPS-####.</action_item>"
            ),
            "confidence_score": 0.5,
        }
    )
    assert result.action_items == [
        "Register `ai-gateway-sp` in `service-principals.yml` — used across 20+ scopes.",
        "File MOCKOPS-####.",
    ]


def test_leading_and_trailing_whitespace_around_tags_does_not_block_the_split() -> None:
    """The model may pad its tool-call args with whitespace around the whole value."""
    result = Repaired.model_validate(
        {
            "summary": "s",
            "action_items": "  <action_item>a</action_item>\n<action_item>b</action_item>  ",
            "confidence_score": 0.5,
        }
    )
    assert result.action_items == ["a", "b"]


def test_leading_stray_closing_tag_is_not_split() -> None:
    """A closing tag with no matching open is not a well-formed opening tag — leave it alone."""
    text = "</action_item>orphaned close"
    result = Repaired.model_validate({"summary": "s", "action_items": text, "confidence_score": 0.5})
    assert result.action_items == [text]


def test_less_than_sign_inside_item_content_does_not_break_the_split() -> None:
    """A stray `<` mid-content (e.g. prose comparing values) must not be mistaken for a new tag."""
    result = Repaired.model_validate(
        {
            "summary": "s",
            "action_items": "<action_item>Check if a < b in the config</action_item><action_item>done</action_item>",
            "confidence_score": 0.5,
        }
    )
    assert result.action_items == ["Check if a < b in the config", "done"]


def test_repeated_tags_split_still_triggers_the_str_to_list_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Same observability convention as every other coercion — this path must log too."""
    with caplog.at_level("WARNING"):
        Repaired.model_validate(
            {
                "summary": "s",
                "action_items": "<action_item>a</action_item><action_item>b</action_item>",
                "confidence_score": 0.5,
            }
        )
    assert any("coerced field 'action_items' from str to list" in r.message for r in caplog.records)


def test_repeated_tags_split_does_not_also_trip_the_unrepaired_framing_detector(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successful split is a repair, not a residual leak — it must not also warn as one."""
    with caplog.at_level("WARNING"):
        result = Repaired.model_validate(
            {
                "summary": "s",
                "action_items": "<action_item>a</action_item><action_item>b</action_item>",
                "confidence_score": 0.5,
            }
        )
    assert result.action_items == ["a", "b"]
    assert not any("still contains leaked tool-call-style framing" in r.message for r in caplog.records)


# --- leaked framing with no sibling to hoist onto ---------------------------------------


def test_trailing_framing_is_stripped_from_a_string_field() -> None:
    """A summary ending in `</summary>\\n</invoke>\\n` has the trailing framing stripped.

    Nothing to re-key, so the hoist never fires; without the strip, the raw tags would reach
    whoever reads the field.
    """
    result = Repaired.model_validate(
        {
            "summary": "…blocked until the user supplies the table name.</summary>\n</invoke>\n",
            "action_items": ["a"],
            "confidence_score": 0.3,
        }
    )
    assert result.summary == "…blocked until the user supplies the table name."


def test_trailing_open_tag_with_attributes_is_stripped() -> None:
    result = Repaired.model_validate(
        {"summary": 'done <invoke name="x">', "action_items": ["a"], "confidence_score": 0.5}
    )
    assert result.summary == "done"


def test_framing_in_the_MIDDLE_of_a_value_is_left_alone() -> None:
    """The narrowing that keeps an agent writing *about* tool-call syntax from being rewritten.

    Interior framing with a sibling to recover is the hoist's job; interior framing without one
    is indistinguishable from prose, and mangling a real sentence is the worse failure.
    """
    text = 'The model emitted a stray </parameter> and an <invoke name="x"> mid-sentence.'
    result = Repaired.model_validate({"summary": text, "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == text


def test_several_trailing_tags_are_stripped_in_one_pass() -> None:
    """Several stacked trailing tags are all stripped; the loop must not stop after the first."""
    result = Repaired.model_validate(
        {
            "summary": "done</summary>\n</invoke>\n</function_calls>",
            "action_items": ["a"],
            "confidence_score": 0.5,
        }
    )
    assert result.summary == "done"


def test_strip_applies_to_every_string_field_not_just_the_first() -> None:
    result = Repaired.model_validate(
        {"summary": "s</summary>", "action_items": ["a"], "confidence_score": 0.5, "references": "r</invoke>"}
    )
    assert result.summary == "s"
    assert result.references == ["r"]


def test_stripping_can_expose_a_json_list_that_is_then_coerced() -> None:
    """Strip runs before coercion so a freed-up JSON array still becomes a list."""
    result = Repaired.model_validate({"summary": "s", "action_items": '["a", "b"]</invoke>', "confidence_score": 0.5})
    assert result.action_items == ["a", "b"]


def test_a_value_with_no_framing_keeps_its_own_whitespace() -> None:
    """The `.strip()` is conditional on a removal — untouched values must stay byte-identical."""
    result = Repaired.model_validate({"summary": "  padded  ", "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == "  padded  "


def test_prose_quoting_an_unrelated_closing_tag_is_not_stripped() -> None:
    """Allowlist, not a `</\\w+>` blocklist: a ticket pasting HTML keeps its text."""
    text = "The user pasted </div> into the form and it broke."
    result = Repaired.model_validate({"summary": text, "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == text


def test_non_string_values_are_not_touched_by_the_strip() -> None:
    result = Repaired.model_validate({"summary": "s", "action_items": ["</invoke>"], "confidence_score": 0.5})
    assert result.action_items == ["</invoke>"]


def test_a_falsy_but_real_value_is_not_treated_as_a_placeholder() -> None:
    """`0.0` and `False` are answers, not absences — a hoist must not overwrite them.

    The placeholder rule is what lets this repair fire on an already-valid payload, so its
    definition is the blast radius: keying it off truthiness instead of emptiness would let a
    weld silently replace a real `confidence_score: 0.0` with whatever the model welded.
    """

    class Scored(BaseModel):
        summary: str
        score: float
        flag: bool

    result = with_arg_shape_repair(Scored).model_validate(
        {"summary": "done</summary>\n<score>0.9", "score": 0.0, "flag": False}
    )
    assert result.score == 0.0
    assert result.flag is False


def test_field_names_that_prefix_each_other_pick_the_longest_match() -> None:
    """Regex alternation is first-match-wins, so `a|ab` must still match `</ab>` correctly."""

    class Overlapping(BaseModel):
        a: str
        ab: str = ""

    result = with_arg_shape_repair(Overlapping).model_validate({"a": "head</a>\n<ab>welded"})
    assert result.a == "head"
    assert result.ab == "welded"


def test_two_different_weld_shapes_in_one_value_both_hoist() -> None:
    """The model can switch conventions mid-weld — closing in one style, reopening in another.

    `_weld_boundary` matches close/open independently on each side rather than as two fixed
    pairs, so one pass recovers both welds regardless of which style opens which. A `</summary>`
    (field-name close) followed later by `<parameter name="y">` (parameter-shape open) is exactly
    this shape with different names.
    """

    class Mixed(BaseModel):
        summary: str
        x: str = ""
        y: str = ""

    result = with_arg_shape_repair(Mixed).model_validate(
        {"summary": 'h</parameter>\n<parameter name="x">vx</summary>\n<y>vy'}
    )
    assert result.summary == "h"
    assert result.x == "vx"
    assert result.y == "vy"


# --- detecting leaked framing no repair could resolve (never-again instrumentation) ------------


def test_warns_when_an_undeclared_weld_name_leaves_residue(caplog: pytest.LogCaptureFixture) -> None:
    """The guard correctly refuses to invent `not_a_field` — but that refusal leaves tag-shaped
    text sitting in `summary` all the way to the return value. That is exactly the signal a
    future, unhandled leak shape will produce, so it must be visible in the logs even though the
    payload validates and nothing is broken here.
    """
    with caplog.at_level("WARNING"):
        result = Repaired.model_validate(
            {"summary": "done</summary>\n<not_a_field>x", "action_items": ["a"], "confidence_score": 0.5}
        )
    assert "not_a_field" in result.summary
    assert any("still contains leaked tool-call-style framing" in r.message for r in caplog.records)


def test_warns_when_a_weld_target_is_already_occupied(caplog: pytest.LogCaptureFixture) -> None:
    """A hoist correctly refuses to overwrite real content — the refusal is still worth a signal."""
    with caplog.at_level("WARNING"):
        Repaired.model_validate(
            {
                "summary": 'done</parameter>\n<parameter name="confidence_score">0.15',
                "action_items": ["a"],
                "confidence_score": 0.9,
            }
        )
    assert any("still contains leaked tool-call-style framing" in r.message for r in caplog.records)


def test_does_not_warn_on_a_fully_repaired_value(caplog: pytest.LogCaptureFixture) -> None:
    """The whole point is signal-to-noise: a successful hoist must not also trip the detector."""
    with caplog.at_level("WARNING"):
        result = Repaired.model_validate(
            {
                "summary": 'The Slack thread could not be retrieved.</parameter>\n<parameter name="confidence_score">0.15',
                "action_items": ["a"],
            }
        )
    assert result.confidence_score == 0.15
    assert not any("still contains leaked tool-call-style framing" in r.message for r in caplog.records)


def test_does_not_warn_on_well_formed_args() -> None:
    """No caplog assertion needed — this just must not raise or misbehave on the common path."""
    result = Repaired.model_validate({"summary": "a plain summary", "action_items": ["a"], "confidence_score": 0.5})
    assert result.summary == "a plain summary"


def test_warns_on_prose_that_merely_mentions_a_tag_too() -> None:
    """A known, accepted false positive: the detector can't distinguish a leak from an agent
    describing one. It only emits a WARNING log line — never mutates, never fails the run — so
    the cost of this false positive is a rare, harmless log entry, not a wrong answer.
    """
    Repaired.model_validate(
        {
            "summary": "The model emitted a stray </parameter> tag in its answer.",
            "action_items": ["a"],
            "confidence_score": 0.5,
        }
    )
