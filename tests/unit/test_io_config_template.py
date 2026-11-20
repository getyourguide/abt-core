"""Tests for :mod:`abt.context.io_config_template`."""

from __future__ import annotations

import pytest
from jinja2.exceptions import UndefinedError

from abt.context import EnvVarError, VarCallable
from abt.context.io_config_template import (
    references_env_var,
    render_config_tree,
    render_io_config_value,
    render_runtime_config_tree,
    render_runtime_config_value,
)


def test_render_io_config_value_strict_raises_on_missing_var() -> None:
    vc = VarCallable({})
    with pytest.raises(UndefinedError):
        render_io_config_value("{{ var('missing') }}", var_callable=vc, strict=True)


def test_render_io_config_value_lenient_returns_original_on_missing_var() -> None:
    vc = VarCallable({})
    raw = "{{ var('missing') }}"
    out = render_io_config_value(raw, var_callable=vc, strict=False)
    assert out == raw


def test_render_io_config_value_strict_resolves_var() -> None:
    vc = VarCallable({"x": "ok"})
    out = render_io_config_value("{{ var('x') }}", var_callable=vc, strict=True)
    assert out == "ok"


def test_render_io_config_value_non_string_unchanged() -> None:
    vc = VarCallable({})
    assert render_io_config_value(42, var_callable=vc, strict=True) == 42


def test_render_io_config_value_resolves_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_IO_CONFIG_FLAG", "true")
    vc = VarCallable({})
    out = render_io_config_value("{{ env_var('ABT_TEST_IO_CONFIG_FLAG', type='bool') }}", var_callable=vc, strict=True)
    assert out == "True"  # Jinja always stringifies the rendered template output


def test_render_io_config_value_env_var_missing_no_default_raises_even_when_lenient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlike a ``var()`` miss, a bad ``env_var()`` call must raise regardless of ``strict``."""
    monkeypatch.delenv("ABT_TEST_IO_CONFIG_MISSING", raising=False)
    vc = VarCallable({})
    with pytest.raises(EnvVarError):
        render_io_config_value("{{ env_var('ABT_TEST_IO_CONFIG_MISSING') }}", var_callable=vc, strict=False)


# --- deferred env_var(): the whole expression is kept for run time ------------------------------


@pytest.mark.parametrize(
    ("template", "env", "expected"),
    [
        ("{{ env_var('E2E_REGION') | lower }}", {"E2E_REGION": "EU-West"}, "eu-west"),
        ("{{ env_var('E2E_X', '') or 'fb' }}", {}, "fb"),
        ("{{ env_var('E2E_X', '') or 'fb' }}", {"E2E_X": "set"}, "set"),
        ("{% if env_var('E2E_FLAG', '') %}on{% else %}off{% endif %}", {"E2E_FLAG": "1"}, "on"),
        ("{% if env_var('E2E_FLAG', '') %}on{% else %}off{% endif %}", {}, "off"),
        ("{{ env_var('E2E_MISSING', 'dflt') }}", {}, "dflt"),
    ],
)
def test_deferred_env_var_keeps_the_whole_expression(
    monkeypatch: pytest.MonkeyPatch, template: str, env: dict[str, str], expected: str
) -> None:
    for name in ("E2E_REGION", "E2E_X", "E2E_FLAG", "E2E_MISSING"):
        monkeypatch.delenv(name, raising=False)
    compiled = render_io_config_value(template, var_callable=VarCallable({}), strict=True, defer_env_var=True)
    assert compiled == template  # stored unrendered: secrets and env logic stay out of the manifest
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert render_runtime_config_value(compiled) == expected


def test_deferred_env_var_missing_without_default_is_a_clear_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("E2E_MISSING", raising=False)
    with pytest.raises(EnvVarError, match="E2E_MISSING"):
        render_runtime_config_value("{{ env_var('E2E_MISSING') | lower }}")


def test_deferred_env_var_freezes_var_calls_at_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    """``var()`` is compile-time: its value is frozen into the kept expression (quotes escaped)."""
    template = "{{ var('base') }}/{{ env_var('E2E_TOKEN', var('fallback', default=\"d\")) | upper }}"
    compiled = render_io_config_value(
        template, var_callable=VarCallable({"base": 'it\'s "q"'}), strict=True, defer_env_var=True
    )
    assert "var(" not in compiled.replace("env_var(", "")
    monkeypatch.setenv("E2E_TOKEN", "tok")
    assert render_runtime_config_value(compiled) == 'it\'s "q"/TOK'
    monkeypatch.delenv("E2E_TOKEN")
    assert render_runtime_config_value(compiled) == 'it\'s "q"/D'


def test_deferred_env_var_missing_compile_var_fails_compile() -> None:
    with pytest.raises(UndefinedError, match="nope"):
        render_io_config_value(
            "{{ var('nope') }}{{ env_var('E2E_X', '') }}", var_callable=VarCallable({}), strict=True, defer_env_var=True
        )


def test_deferred_env_var_non_literal_var_args_fail_compile() -> None:
    with pytest.raises(UndefinedError, match="literals"):
        render_io_config_value(
            "{{ var(env_var('E2E_X', 'a')) }}", var_callable=VarCallable({"a": "1"}), strict=True, defer_env_var=True
        )


def test_runtime_tree_coerces_middleware_scalars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("E2E_LIMIT", "7")
    compiled = render_config_tree(
        [{"model_call_limit": {"max_model_calls": "{{ env_var('E2E_LIMIT') | int + 1 }}", "x": "{{ var('n') }}"}}],
        var_callable=VarCallable({"n": "3"}),
        coerce_scalars=True,
        defer_env_var=True,
    )
    assert compiled[0]["model_call_limit"]["x"] == 3
    assert render_runtime_config_tree(compiled, coerce_scalars=True) == [
        {"model_call_limit": {"max_model_calls": 8, "x": 3}}
    ]


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{{ env_var('A') }}", True),
        ("{% set get = env_var %}{{ get('A') }}", True),
        ("{{ var('x') }}-env_var", False),
        ("{{ var('env_var') }}", False),
        ("{# env_var #}{{ var('x') }}", False),
        ("{{ unterminated", True),
    ],
)
def test_references_env_var_follows_the_jinja_parse(template: str, expected: bool) -> None:
    assert references_env_var(template) is expected


def test_mention_of_env_var_in_text_does_not_defer_the_value() -> None:
    value = render_io_config_value(
        "{{ var('region') }}-env_var", var_callable=VarCallable({"region": "eu"}), strict=True, defer_env_var=True
    )
    assert value == "eu-env_var"
