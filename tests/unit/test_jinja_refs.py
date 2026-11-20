"""Unit tests for Jinja reference extraction (masking + AST walk)."""

from __future__ import annotations

import pytest

from abt.context.jinja_refs import (
    extract_config_var_names,
    extract_context_refs,
    extract_context_refs_with_var_calls,
    extract_required_var_names,
    extract_source_refs,
    extract_upstream_refs,
    io_required_var_names_from_config,
    mask_code_spans_flat,
    template_has_var_calls,
)


def test_mask_code_spans_flat_masks_closed_fence_block() -> None:
    text = "pre ```inside``` post"
    masked, toks = mask_code_spans_flat(text)
    assert len(toks) == 1
    assert "inside" in toks[0]
    assert "\x000\x00" in masked
    assert "inside" not in masked


def test_extract_context_refs_simple() -> None:
    body = "see {{ context.local('ctx', path='p') }}"
    ctx = extract_context_refs(body)
    assert len(ctx) == 1
    assert ctx[0].provider == "local"
    assert ctx[0].name == "ctx"


def test_extract_context_refs_same_name_different_provider_raises() -> None:
    body = "{{ context.local('n', path='a') }} {{ context.s3('n', bucket='b', key='k') }}"
    with pytest.raises(ValueError, match="both"):
        extract_context_refs(body)


def test_extract_context_refs_conflicting_kwargs_raises() -> None:
    body = "{{ context.s3('n', bucket='b1', key='k') }} {{ context.s3('n', bucket='b2', key='k') }}"
    with pytest.raises(ValueError, match="Conflicting context kwargs"):
        extract_context_refs(body)


def test_extract_context_refs_with_var_calls_detects_var() -> None:
    ctx, has_var = extract_context_refs_with_var_calls("{{ var('x') }}")
    assert has_var is True
    assert ctx == []


def test_template_has_var_calls_invalid_jinja_returns_true() -> None:
    assert template_has_var_calls("{{ unclosed") is True


def test_extract_required_var_names_invalid_template_returns_empty() -> None:
    assert extract_required_var_names("{{ oops") == set()


def test_extract_required_var_names_finds_required_vars() -> None:
    names = extract_required_var_names("{{ var('need_me') }} {{ var('ok', 'd') }}")
    assert names == {"need_me"}


def test_extract_source_refs_lists_unique_names() -> None:
    assert extract_source_refs("{{ source('gh') }} {{ source('gh') }}") == ["gh"]


def test_extract_source_refs_invalid_jinja_raises() -> None:
    with pytest.raises(ValueError, match="Invalid Jinja"):
        extract_source_refs("{{ source(")


def test_extract_upstream_refs_finds_names_in_declaration_order() -> None:
    text = "{{ upstream('a') }} and {{ upstream('b') }} and {{ upstream('a') }}"
    assert extract_upstream_refs(text) == ["a", "b"]


def test_extract_upstream_refs_returns_empty_for_no_calls() -> None:
    assert extract_upstream_refs("plain text, no jinja") == []


def test_extract_context_refs_only_contexts() -> None:
    refs = extract_context_refs('{{ context.confluence("w", page_id="1") }}')
    assert len(refs) == 1
    assert refs[0].provider == "confluence"


def test_extract_config_var_names_required_and_optional() -> None:
    req, opt = extract_config_var_names(
        {
            "a": "{{ var('x') }}",
            "b": "{{ var('y', '') }}",
            "n": 50,
            "flag": True,
        }
    )
    assert req == {"x"}
    assert opt == {"y"}


def test_extract_config_var_names_same_name_required_and_optional() -> None:
    """If *z* appears both with and without default, treat as required."""
    req, opt = extract_config_var_names(
        {
            "a": "{{ var('z', '') }}",
            "b": "{{ var('z') }}",
        }
    )
    assert req == {"z"}
    assert opt == set()


def test_extract_config_var_names_default_kwarg() -> None:
    req, opt = extract_config_var_names({"a": "{{ var('w', default='') }}"})
    assert req == set()
    assert opt == {"w"}


def test_io_required_var_names_from_config_sorted() -> None:
    assert io_required_var_names_from_config(
        {"b": "{{ var('z') }}", "a": "{{ var('a') }}", "c": "{{ var('z', '') }}"}
    ) == ("a", "z")
