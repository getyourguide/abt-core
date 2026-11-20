"""Tests for :mod:`abt.secrets`."""

from __future__ import annotations

import json

import pytest

from abt.exceptions import EnvVarResolutionError
from abt.secrets import deep_resolve, resolve_value


class TestResolveEnv:
    def test_simple_expansion(self, monkeypatch):
        monkeypatch.setenv("MY_TOKEN", "secret123")
        assert resolve_value("Bearer {{ env_var('MY_TOKEN') }}") == "Bearer secret123"

    def test_multiple_calls(self, monkeypatch):
        monkeypatch.setenv("A", "one")
        monkeypatch.setenv("B", "two")
        assert resolve_value("{{ env_var('A') }}-{{ env_var('B') }}") == "one-two"

    def test_unset_var_no_default_raises(self, monkeypatch):
        monkeypatch.delenv("MISSING_XYZ", raising=False)
        with pytest.raises(EnvVarResolutionError) as exc_info:
            resolve_value("{{ env_var('MISSING_XYZ') }}")
        assert exc_info.value.code == "E_ENV_VAR_MISSING"

    def test_unset_var_with_default_falls_back(self, monkeypatch):
        monkeypatch.delenv("MISSING_XYZ", raising=False)
        assert resolve_value("{{ env_var('MISSING_XYZ', 'fallback') }}") == "fallback"

    def test_literal_value_returned_as_is(self, monkeypatch):
        monkeypatch.setenv("MY_TOKEN", "ghp_literalvalue")
        assert resolve_value("Bearer {{ env_var('MY_TOKEN') }}") == "Bearer ghp_literalvalue"

    def test_text_without_env_var_call_untouched(self):
        assert resolve_value("plain text, no calls here") == "plain text, no calls here"

    def test_malformed_call_raises(self):
        with pytest.raises(EnvVarResolutionError) as exc_info:
            resolve_value("{{ env_var(no_quotes) }}")
        assert exc_info.value.code == "E_ENV_VAR_TEMPLATE"

    def test_resolved_value_containing_env_var_substring_does_not_raise(self, monkeypatch):
        monkeypatch.setenv("DOC_TIP", "see env_var(FOO) for details")
        assert resolve_value("{{ env_var('DOC_TIP') }}") == "see env_var(FOO) for details"

    def test_default_containing_env_var_substring_does_not_raise(self, monkeypatch):
        monkeypatch.delenv("MISSING_XYZ", raising=False)
        result = resolve_value("{{ env_var('MISSING_XYZ', 'call env_var(BAR) yourself') }}")
        assert result == "call env_var(BAR) yourself"

    def test_plain_text_mentioning_env_var_without_braces_untouched(self):
        assert resolve_value("see env_var('X') in the docs") == "see env_var('X') in the docs"


class TestJsonLoaderIntegration:
    def test_load_mcp_json_with_literal_env_var(self, tmp_path, monkeypatch):
        from abt.mcps.json_loader import load_mcp_json

        monkeypatch.setenv("MCP_TOKEN", "literal-token")
        src = {
            "type": "http",
            "url": "https://example.com/mcp/",
            "headers": {"Authorization": "Bearer {{ env_var('MCP_TOKEN') }}"},
        }
        p = tmp_path / "lit.json"
        p.write_text(json.dumps(src))

        cfg = load_mcp_json(p)
        assert cfg.client_config["headers"]["Authorization"] == "Bearer literal-token"

    def test_load_mcp_json_missing_var_raises(self, tmp_path, monkeypatch):
        from abt.mcps.json_loader import load_mcp_json

        monkeypatch.delenv("MISSING_MCP_TOKEN", raising=False)
        src = {
            "type": "http",
            "url": "https://example.com/mcp/",
            "headers": {"Authorization": "Bearer {{ env_var('MISSING_MCP_TOKEN') }}"},
        }
        p = tmp_path / "missing.json"
        p.write_text(json.dumps(src))

        with pytest.raises(EnvVarResolutionError) as exc_info:
            load_mcp_json(p)
        assert exc_info.value.code == "E_ENV_VAR_MISSING"


class TestDeepResolve:
    def test_nested_dict_and_list(self, monkeypatch):
        monkeypatch.setenv("A", "one")
        monkeypatch.setenv("B", "two")
        obj = {
            "top": "{{ env_var('A') }}",
            "nested": {"inner": "{{ env_var('B') }}", "plain": 3},
            "items": ["{{ env_var('A') }}", "{{ env_var('B') }}", "literal"],
        }
        out = deep_resolve(obj)
        assert out == {
            "top": "one",
            "nested": {"inner": "two", "plain": 3},
            "items": ["one", "two", "literal"],
        }

    def test_non_string_leaves_unchanged(self, monkeypatch):
        monkeypatch.setenv("N", "x")
        assert deep_resolve({"n": 0, "f": 1.5, "b": False, "s": "{{ env_var('N') }}"}) == {
            "n": 0,
            "f": 1.5,
            "b": False,
            "s": "x",
        }
