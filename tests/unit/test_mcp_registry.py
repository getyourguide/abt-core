"""Unit tests for the JSON-driven MCP registry."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from abt.exceptions import EnvVarResolutionError
from abt.infra.config.settings import reset_settings
from abt.mcps.json_loader import discover_and_register, load_mcp_json, resolve_vars
from abt.mcps.registry import MCPRegistry, MCPSourceConfig, configure_mcp_sources


def _tune_mcp(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    """Override fields of the effective MCP tuning (``config.mcp_*`` in ``abt.yaml``) for one test."""
    from dataclasses import replace

    from abt.runtime.effective_config import ConfigResolver

    original = ConfigResolver.resolve_mcp_settings
    monkeypatch.setattr(ConfigResolver, "resolve_mcp_settings", lambda self: replace(original(self), **overrides))


@pytest.fixture(autouse=True)
def _reset_runtime_settings():
    reset_settings()
    yield
    reset_settings()


class TestResolveVars:
    def test_simple_string(self, monkeypatch):
        monkeypatch.setenv("MY_TOKEN", "secret123")
        assert resolve_vars("Bearer {{ env_var('MY_TOKEN') }}") == "Bearer secret123"

    def test_nested_dict(self, monkeypatch):
        monkeypatch.setenv("A", "alpha")
        monkeypatch.setenv("B", "beta")
        result = resolve_vars({"key": "{{ env_var('A') }}", "nested": {"deep": "{{ env_var('B') }}"}})
        assert result == {"key": "alpha", "nested": {"deep": "beta"}}

    def test_list(self, monkeypatch):
        monkeypatch.setenv("X", "expanded")
        assert resolve_vars(["{{ env_var('X') }}", "literal"]) == ["expanded", "literal"]

    def test_non_string_passthrough(self):
        assert resolve_vars(42) == 42
        assert resolve_vars(None) is None
        assert resolve_vars(True) is True

    def test_unset_var_no_default_raises(self, monkeypatch):
        monkeypatch.delenv("DEFINITELY_NOT_SET", raising=False)
        with pytest.raises(EnvVarResolutionError) as exc_info:
            resolve_vars("{{ env_var('DEFINITELY_NOT_SET') }}")
        assert exc_info.value.code == "E_ENV_VAR_MISSING"

    def test_invalid_env_name_syntax_raises(self):
        with pytest.raises(EnvVarResolutionError) as exc_info:
            resolve_vars({"h": "Bearer {{ env_var('not-valid-syntax') }}"})
        assert exc_info.value.code == "E_ENV_VAR_TEMPLATE"


class TestLoadMcpJson:
    def test_http_source(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TOK", "abc")
        src = {
            "type": "http",
            "url": "https://example.com/mcp/",
            "headers": {"Authorization": "Bearer {{ env_var('TOK') }}"},
        }
        p = tmp_path / "test_http.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.name == "test_http"
        assert config.transport == "http"
        assert config.client_config["url"] == "https://example.com/mcp/"
        assert config.client_config["headers"]["Authorization"] == "Bearer abc"

    def test_stdio_source(self, tmp_path, monkeypatch):
        monkeypatch.setenv("API_KEY", "k123")
        src = {
            "type": "stdio",
            "command": "uvx",
            "args": ["--from", "pkg", "cmd"],
            "env": {"API_KEY": "{{ env_var('API_KEY') }}", "STATIC": "val"},
        }
        p = tmp_path / "test_stdio.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.name == "test_stdio"
        assert config.transport == "stdio"
        assert config.client_config["command"] == "uvx"
        assert config.client_config["args"] == ["--from", "pkg", "cmd"]
        assert config.client_config["env"]["API_KEY"] == "k123"
        assert config.client_config["env"]["STATIC"] == "val"

    def test_infers_transport_from_command(self, tmp_path):
        src = {
            "command": "uvx",
            "args": ["a", "b"],
        }
        p = tmp_path / "inferred.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.name == "inferred"
        assert config.transport == "stdio"
        assert config.client_config["command"] == "uvx"

    def test_uses_filename_stem_as_name(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"type": "http", "url": "https://x.com"}))
        config = load_mcp_json(p)
        assert config.name == "bad"

    def test_missing_transport_raises(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({}))
        with pytest.raises(ValueError, match="infer transport"):
            load_mcp_json(p)

    def test_http_missing_url_raises(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"type": "http"}))
        with pytest.raises(ValueError, match="url"):
            load_mcp_json(p)

    def test_stdio_missing_command_raises(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"type": "stdio"}))
        with pytest.raises(ValueError, match="command"):
            load_mcp_json(p)

    def test_invalid_transport_raises(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"type": "grpc"}))
        with pytest.raises(ValueError, match="type"):
            load_mcp_json(p)

    def test_non_object_raises(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps([1, 2, 3]))
        with pytest.raises(ValueError, match="JSON object"):
            load_mcp_json(p)

    def test_missing_env_var_raises(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MISSING_VAR", raising=False)
        src = {
            "type": "http",
            "url": "https://example.com/mcp/",
            "headers": {"Authorization": "Bearer {{ env_var('MISSING_VAR') }}"},
        }
        p = tmp_path / "warn.json"
        p.write_text(json.dumps(src))

        with pytest.raises(EnvVarResolutionError) as exc_info:
            load_mcp_json(p)
        assert exc_info.value.code == "E_ENV_VAR_MISSING"

    def test_env_var_names_collected_from_http_headers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TOK", "abc")
        src = {
            "type": "http",
            "url": "https://example.com/mcp/",
            "headers": {"Authorization": "Bearer {{ env_var('TOK') }}"},
        }
        p = tmp_path / "env_http.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.env_var_names == frozenset({"TOK"})

    def test_env_var_names_collected_from_stdio_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("API_KEY", "k123")
        src = {
            "type": "stdio",
            "command": "uvx",
            "env": {"API_KEY": "{{ env_var('API_KEY') }}", "STATIC": "val"},
        }
        p = tmp_path / "env_stdio.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.env_var_names == frozenset({"API_KEY"})

    def test_env_var_names_empty_when_no_placeholders(self, tmp_path):
        src = {"type": "http", "url": "https://example.com/mcp/"}
        p = tmp_path / "no_placeholders.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.env_var_names == frozenset()

    def test_env_var_names_tolerates_internal_whitespace(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TOK", "abc")
        src = {
            "type": "http",
            "url": "https://example.com/mcp/",
            "headers": {"Authorization": "Bearer {{ env_var( 'TOK' ) }}"},
        }
        p = tmp_path / "whitespace.json"
        p.write_text(json.dumps(src))

        config = load_mcp_json(p)
        assert config.env_var_names == frozenset({"TOK"})


class TestDiscoverAndRegister:
    def test_registers_all_json_files(self, tmp_path):
        for name in ("alpha", "beta"):
            (tmp_path / f"{name}.json").write_text(
                json.dumps(
                    {
                        "type": "http",
                        "url": f"https://{name}.example.com/mcp/",
                    }
                )
            )

        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        assert set(reg.source_names) == {"alpha", "beta"}
        assert all(isinstance(reg._sources[n], Path) for n in reg.source_names)

    def test_registers_all_files_including_bad(self, tmp_path):
        (tmp_path / "bad.json").write_text("not json")
        (tmp_path / "good.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://good.example.com/mcp/",
                }
            )
        )

        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        assert set(reg.source_names) == {"bad", "good"}

    def test_missing_directory_is_noop(self, tmp_path):
        reg = MCPRegistry()
        discover_and_register(tmp_path / "nonexistent", reg)
        assert reg.source_names == []


class TestPluginLoaders:
    """``abt.mcp_loaders`` entry points contribute extra sources alongside JSON files."""

    def test_registers_source_from_plugin_loader(self, tmp_path, monkeypatch):
        class _FakeLoader:
            def load(self, *, config, project_root):
                assert config == {}
                assert project_root == tmp_path
                return MCPSourceConfig(name="plugin_source", transport="http", client_config={"url": "https://x"})

        monkeypatch.setattr(
            "abt.contracts.registry.discover_entrypoint_plugins",
            lambda group, **kw: {"fake": _FakeLoader()} if group == "abt.mcp_loaders" else {},
        )

        reg = MCPRegistry()
        discover_and_register(tmp_path / "mcps", reg)
        assert reg.source_names == ["plugin_source"]

    def test_plugin_loader_dict_result_is_normalized(self, tmp_path, monkeypatch):
        class _FakeLoader:
            def load(self, *, config, project_root):
                return {"name": "dict_source", "transport": "http", "client_config": {"url": "https://x"}}

        monkeypatch.setattr(
            "abt.contracts.registry.discover_entrypoint_plugins",
            lambda group, **kw: {"fake": _FakeLoader()} if group == "abt.mcp_loaders" else {},
        )

        reg = MCPRegistry()
        discover_and_register(tmp_path / "mcps", reg)
        assert reg.source_names == ["dict_source"]

    def test_broken_plugin_loader_is_skipped(self, tmp_path, monkeypatch, caplog):
        class _BrokenLoader:
            def load(self, *, config, project_root):
                raise RuntimeError("boom")

        monkeypatch.setattr(
            "abt.contracts.registry.discover_entrypoint_plugins",
            lambda group, **kw: {"fake": _BrokenLoader()} if group == "abt.mcp_loaders" else {},
        )

        reg = MCPRegistry()
        discover_and_register(tmp_path / "mcps", reg)
        assert reg.source_names == []


class TestLazyLoading:
    def test_not_resolved_until_used(self, tmp_path):
        (tmp_path / "lazy.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://lazy.example.com/mcp/",
                }
            )
        )
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        assert isinstance(reg._sources["lazy"], Path)
        config = reg._resolve("lazy")
        assert isinstance(config, MCPSourceConfig)
        assert config.name == "lazy"
        assert isinstance(reg._sources["lazy"], MCPSourceConfig)

    def test_resolve_caches_result(self, tmp_path):
        (tmp_path / "once.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://once.example.com/mcp/",
                }
            )
        )
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        first = reg._resolve("once")
        second = reg._resolve("once")
        assert first is second

    def test_bad_json_deferred_until_resolve(self, tmp_path):
        (tmp_path / "broken.json").write_text("not json")
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        assert "broken" in reg.source_names
        with pytest.raises(json.JSONDecodeError):
            reg._resolve("broken")

    def test_resolve_all_skips_broken(self, tmp_path, caplog):
        (tmp_path / "good.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://good.example.com/mcp/",
                }
            )
        )
        (tmp_path / "broken.json").write_text("not json")
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        caplog.set_level(logging.ERROR)
        reg._resolve_all()
        assert isinstance(reg._sources["good"], MCPSourceConfig)
        assert isinstance(reg._sources["broken"], Path)
        assert "Failed to load MCP source" in caplog.text

    def test_register_path_name_mismatch_raises(self, tmp_path):
        reg = MCPRegistry()
        path = tmp_path / "source_a.json"
        path.write_text("{}")
        with pytest.raises(ValueError, match="register_path name mismatch"):
            reg.register_path("source_b", path)

    def test_unknown_source_raises(self):
        reg = MCPRegistry()
        with pytest.raises(ValueError, match="Unknown source"):
            reg._resolve("nonexistent")


@pytest.fixture()
def registry() -> MCPRegistry:
    reg = MCPRegistry()
    reg.register(
        MCPSourceConfig(
            name="test_source",
            transport="http",
            client_config={
                "transport": "http",
                "url": "https://example.com/mcp/",
                "headers": {"Authorization": "Bearer fake"},
            },
            url_template="https://example.com/mcp/",
        )
    )
    return reg


class TestParseSpec:
    def test_specific_tool(self, registry: MCPRegistry):
        source, tool = registry._parse_spec("test_source__tool_a")
        assert source == "test_source"
        assert tool == "tool_a"

    def test_wildcard_accepted(self, registry: MCPRegistry):
        source, tool = registry._parse_spec("test_source__*")
        assert source == "test_source"
        assert tool == "*"

    def test_no_separator_raises(self, registry: MCPRegistry):
        with pytest.raises(ValueError, match="source__tool_name"):
            registry._parse_spec("bad_spec")

    def test_unknown_source_raises(self, registry: MCPRegistry):
        with pytest.raises(ValueError, match="Unknown source"):
            registry._parse_spec("nonexistent__tool_a")

    def test_empty_tool_name_raises(self, registry: MCPRegistry):
        with pytest.raises(ValueError, match="Empty tool name"):
            registry._parse_spec("test_source__")

    def test_whitespace_only_tool_name_raises(self, registry: MCPRegistry):
        with pytest.raises(ValueError, match="Empty tool name"):
            registry._parse_spec("test_source__   ")


class TestSourceSemaphore:
    def test_get_source_semaphore_reuses_same_instance(self) -> None:
        reg = MCPRegistry()
        a = reg._get_source_semaphore("src1", 3)
        b = reg._get_source_semaphore("src1", 3)
        assert a is b

    def test_get_source_semaphore_keeps_first_when_limit_changes(self, caplog: pytest.LogCaptureFixture) -> None:
        reg = MCPRegistry()
        caplog.set_level(logging.WARNING)
        first = reg._get_source_semaphore("dyn", 2)
        second = reg._get_source_semaphore("dyn", 5)
        assert first is second
        assert any("keeping existing semaphore" in r.message for r in caplog.records)

    def test_log_retry_before_sleep_without_max_attempt_number(self, caplog: pytest.LogCaptureFixture) -> None:
        outcome = MagicMock()
        outcome.failed = True
        outcome.exception.return_value = RuntimeError("boom")
        state = MagicMock()
        state.outcome = outcome
        state.next_action = MagicMock()
        state.next_action.sleep = 0.25
        state.attempt_number = 1
        state.retry_object = MagicMock()
        state.retry_object.stop = object()
        caplog.set_level(logging.WARNING)
        MCPRegistry._log_retry_before_sleep(state, source_name="mysrc", action="tools")
        assert "mysrc" in caplog.text
        assert "attempt 1/?" in caplog.text


class TestValidateSpecs:
    def test_valid_specs(self, registry: MCPRegistry):
        assert registry.validate_specs(["test_source__tool_a"]) == []

    def test_missing_separator(self, registry: MCPRegistry):
        errors = registry.validate_specs(["bad_spec"])
        assert len(errors) == 1
        assert "source__tool_name" in errors[0]

    def test_unknown_source(self, registry: MCPRegistry):
        errors = registry.validate_specs(["nope__tool_a"])
        assert len(errors) == 1
        assert "Unknown source" in errors[0]

    def test_unknown_tool_name_not_validated(self, registry: MCPRegistry):
        assert registry.validate_specs(["test_source__any_tool_name"]) == []

    def test_multiple_errors(self, registry: MCPRegistry):
        errors = registry.validate_specs(["bad", "nope__x"])
        assert len(errors) == 2

    def test_wildcard_is_valid(self, registry: MCPRegistry):
        assert registry.validate_specs(["test_source__*"]) == []

    def test_empty_tool_name_rejected(self, registry: MCPRegistry):
        errors = registry.validate_specs(["test_source__"])
        assert len(errors) == 1
        assert "Empty tool name" in errors[0]

    def test_whitespace_only_tool_name_rejected(self, registry: MCPRegistry):
        errors = registry.validate_specs(["test_source__  \t"])
        assert len(errors) == 1
        assert "Empty tool name" in errors[0]


class TestRegistration:
    def test_source_names(self, registry: MCPRegistry):
        assert "test_source" in registry.source_names

    def test_list_mcp_sources_for_docs(self, registry: MCPRegistry):
        rows = registry.list_mcp_sources_for_docs()
        assert len(rows) == 1
        assert rows[0]["name"] == "test_source"
        assert rows[0]["url"] == "https://example.com/mcp/"

    def test_list_mcp_sources_for_docs_contract(self, registry: MCPRegistry):
        for row in registry.list_mcp_sources_for_docs():
            assert set(row.keys()) == {"name", "url", "transport"}
            assert all(isinstance(row[k], str) for k in row)

    def test_register_replaces(self, registry: MCPRegistry):
        registry.register(
            MCPSourceConfig(
                name="test_source",
                transport="http",
                client_config={
                    "transport": "http",
                    "url": "https://new.example.com/",
                },
                url_template="https://new.example.com/",
            )
        )
        rows = registry.list_mcp_sources_for_docs()
        assert rows[0]["url"] == "https://new.example.com/"


class TestStrictSourceValidation:
    def test_validate_sources_strict_passes_for_resolved_sources(self, registry: MCPRegistry):
        registry.validate_sources_strict()

    def test_validate_sources_strict_fails_on_missing_env_var(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MISSING_TOKEN", raising=False)
        (tmp_path / "broken.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://example.com/mcp/",
                    "headers": {"Authorization": "Bearer {{ env_var('MISSING_TOKEN') }}"},
                }
            )
        )
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        with pytest.raises(ValueError, match="MCP source validation failed"):
            reg.validate_sources_strict()

    def test_validate_sources_strict_reports_load_failures(self, tmp_path):
        (tmp_path / "broken.json").write_text("not json")
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        with pytest.raises(ValueError, match="broken"):
            reg.validate_sources_strict()

    def test_validate_sources_strict_only_skips_unselected_broken_source(self, tmp_path, monkeypatch):
        """``only`` scopes validation — a broken, unselected source never raises."""
        monkeypatch.delenv("MISSING_TOKEN", raising=False)
        (tmp_path / "broken.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://example.com/mcp/",
                    "headers": {"Authorization": "Bearer {{ env_var('MISSING_TOKEN') }}"},
                }
            )
        )
        (tmp_path / "fine.json").write_text(json.dumps({"type": "http", "url": "https://example.com/mcp/"}))
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        reg.validate_sources_strict(only=frozenset({"fine"}))

    def test_validate_sources_strict_only_still_raises_for_selected_broken_source(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MISSING_TOKEN", raising=False)
        (tmp_path / "broken.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://example.com/mcp/",
                    "headers": {"Authorization": "Bearer {{ env_var('MISSING_TOKEN') }}"},
                }
            )
        )
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        with pytest.raises(ValueError, match="MCP source validation failed"):
            reg.validate_sources_strict(only=frozenset({"broken"}))

    def test_declared_env_var_names_path_backed_source_no_resolution_needed(self, tmp_path, monkeypatch):
        """Declared names come from raw text — never needs the var to actually be set."""
        monkeypatch.delenv("SOME_UNSET_TOKEN", raising=False)
        (tmp_path / "broken.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://example.com/mcp/",
                    "headers": {"Authorization": "Bearer {{ env_var('SOME_UNSET_TOKEN') }}"},
                }
            )
        )
        reg = MCPRegistry()
        discover_and_register(tmp_path, reg)
        assert reg.declared_env_var_names(["broken"]) == frozenset({"SOME_UNSET_TOKEN"})

    def test_declared_env_var_names_already_resolved_source(self, registry: MCPRegistry):
        """A source registered directly (e.g. a plugin loader) reads its cached names."""
        assert registry.declared_env_var_names(["test_source"]) == frozenset()

    def test_declared_env_var_names_unknown_source_ignored(self, registry: MCPRegistry):
        assert registry.declared_env_var_names(["nonexistent"]) == frozenset()


class TestCacheManagement:
    def test_clear_cache(self, registry: MCPRegistry):
        registry._cache = {("test_source", "target/run_results", "abc123"): ["fake_tool"]}
        registry.clear_cache()
        assert registry._cache == {}

    def test_reset_clears_sources_cache_and_semaphores(self, registry: MCPRegistry):
        registry._cache = {("test_source", "target/run_results", "abc123"): ["fake_tool"]}
        registry._source_semaphores["test_source"] = (1, asyncio.Semaphore(1))
        registry.reset()
        assert registry._sources == {}
        assert registry._cache == {}
        assert registry._source_semaphores == {}


class TestConfigureMcpSources:
    def test_configure_mcp_sources_clear_existing(self, tmp_path: Path, mcp_registry_isolated):
        from abt.mcps.registry import mcp_registry

        mcp_registry.register(
            MCPSourceConfig(
                name="stale",
                transport="http",
                client_config={"transport": "http", "url": "https://stale.example.com/mcp/"},
            )
        )
        (tmp_path / "fresh.json").write_text(
            json.dumps(
                {
                    "type": "http",
                    "url": "https://fresh.example.com/mcp/",
                }
            )
        )

        configure_mcp_sources(tmp_path, clear_existing=True)

        assert "stale" not in mcp_registry.source_names
        assert "fresh" in mcp_registry.source_names


class TestToolDiscovery:
    def test_adiscover_all_tools_returns_names_and_descriptions(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(monkeypatch, mcp_get_tools_timeout_seconds=1.0, mcp_get_tools_retries=0)

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                return [
                    SimpleNamespace(name="search_code", description="Search source code"),
                    SimpleNamespace(name="list_pull_requests", description="List pull requests"),
                ]

        with patch("abt.mcps.adapter.build_mcp_adapter", _FakeClient):
            discovered = asyncio.run(registry.adiscover_all_tools())

        assert list(discovered.keys()) == ["test_source"]
        assert discovered["test_source"][0]["name"] == "list_pull_requests"
        assert discovered["test_source"][1]["name"] == "search_code"

    def test_discover_all_tools_sync_wrapper(self, registry: MCPRegistry, monkeypatch):
        monkeypatch.setattr(
            registry,
            "adiscover_all_tools",
            lambda only=None: asyncio.sleep(0, result={"test_source": [{"name": "a", "description": ""}]}),
        )
        assert registry.discover_all_tools()["test_source"][0]["name"] == "a"

    def test_adiscover_all_tools_returns_empty_on_discovery_failure(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(monkeypatch, mcp_get_tools_timeout_seconds=1.0, mcp_get_tools_retries=0)

        class _FailingClient:
            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                raise RuntimeError("503 service unavailable")

        with patch("abt.mcps.adapter.build_mcp_adapter", _FailingClient):
            discovered = asyncio.run(registry.adiscover_all_tools())

        assert discovered["test_source"] == []

    def test_adiscover_all_tools_retries_transient_error(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(
            monkeypatch, mcp_get_tools_timeout_seconds=1.0, mcp_get_tools_retries=2, mcp_get_tools_retry_base_ms=1
        )

        class _FlakyClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _FlakyClient.calls += 1
                if _FlakyClient.calls == 1:
                    raise RuntimeError("503 service unavailable")
                return [SimpleNamespace(name="search_code", description="Search")]

        with patch("abt.mcps.adapter.build_mcp_adapter", _FlakyClient):
            discovered = asyncio.run(registry.adiscover_all_tools())

        assert discovered["test_source"] == [{"name": "search_code", "description": "Search"}]
        assert _FlakyClient.calls == 2

    def test_adiscover_all_tools_does_not_retry_non_retryable_client_error(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(
            monkeypatch, mcp_get_tools_timeout_seconds=1.0, mcp_get_tools_retries=2, mcp_get_tools_retry_base_ms=1
        )

        class _BadClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _BadClient.calls += 1
                raise RuntimeError("400 bad request")

        with patch("abt.mcps.adapter.build_mcp_adapter", _BadClient):
            discovered = asyncio.run(registry.adiscover_all_tools())

        assert discovered["test_source"] == []
        assert _BadClient.calls == 1

    def test_adiscover_all_tools_exception_group_auth_error_does_not_retry(self, registry: MCPRegistry, monkeypatch):
        """Same root-cause-extraction fix as ``McpToolLoader``: a real MCP client raises
        auth failures wrapped in an ``ExceptionGroup`` (anyio TaskGroup), which must not
        be treated as an unclassified/retryable error."""
        _tune_mcp(
            monkeypatch, mcp_get_tools_timeout_seconds=1.0, mcp_get_tools_retries=2, mcp_get_tools_retry_base_ms=1
        )

        class _AuthClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _AuthClient.calls += 1
                request = httpx.Request("POST", "https://example.com/mcp")
                response = httpx.Response(401, request=request)
                inner = httpx.HTTPStatusError("unauthorized", request=request, response=response)
                raise ExceptionGroup("unhandled errors in a TaskGroup", [inner])

        with patch("abt.mcps.adapter.build_mcp_adapter", _AuthClient):
            discovered = asyncio.run(registry.adiscover_all_tools())

        assert discovered["test_source"] == []
        assert _AuthClient.calls == 1

    def test_adiscover_all_tools_logs_env_hint_for_auth_error(self, monkeypatch, caplog):
        _tune_mcp(monkeypatch, mcp_get_tools_timeout_seconds=1.0, mcp_get_tools_retries=0)

        reg = MCPRegistry()
        reg.register(
            MCPSourceConfig(
                name="withenv",
                transport="http",
                client_config={"url": "https://example.com/mcp/"},
                env_var_names=frozenset({"MMI_TOKEN"}),
            )
        )

        class _AuthClient:
            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                raise PermissionError("401 unauthorized")

        with patch("abt.mcps.adapter.build_mcp_adapter", _AuthClient), caplog.at_level(logging.ERROR):
            asyncio.run(reg.adiscover_all_tools())

        assert "(env: MMI_TOKEN)" in caplog.text


@pytest.mark.xdist_group("mcp_cache")
class TestToolListCache:
    @staticmethod
    def _fake_client_class():
        class _Fake:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _Fake.calls += 1
                t = SimpleNamespace(name="tool_a")
                return [t]

        return _Fake

    def test_cache_hit_skips_second_get_tools(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(monkeypatch, mcp_tool_cache_ttl_seconds=3600.0)
        fake_cls = self._fake_client_class()

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", fake_cls),
        ):
            asyncio.run(registry.aload_tools(["test_source__tool_a"]))
            asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert fake_cls.calls == 1

    def test_cache_expires_after_ttl(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(monkeypatch, mcp_tool_cache_ttl_seconds=60.0)
        fake_cls = self._fake_client_class()
        timer_values = itertools.chain([1000.0], itertools.repeat(1061.0))
        monkeypatch.setattr(registry, "_cache_timer", lambda: next(timer_values))

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", fake_cls),
        ):
            asyncio.run(registry.aload_tools(["test_source__tool_a"]))
            asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert fake_cls.calls == 2

    def test_ttl_zero_disables_cache(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(monkeypatch, mcp_tool_cache_ttl_seconds=0.0)
        fake_cls = self._fake_client_class()

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", fake_cls),
        ):
            asyncio.run(registry.aload_tools(["test_source__tool_a"]))
            asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert fake_cls.calls == 2

    def test_get_tools_timeout_returns_empty(self, registry: MCPRegistry, monkeypatch, caplog):
        _tune_mcp(monkeypatch, mcp_tool_cache_ttl_seconds=0.0, mcp_get_tools_timeout_seconds=0.01)

        class _SlowClient:
            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                await asyncio.sleep(0.05)
                return [SimpleNamespace(name="tool_a")]

        caplog.set_level(logging.WARNING)
        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", _SlowClient),
        ):
            tools = asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert tools == []
        assert "timed out while loading tools" in caplog.text

    def test_timeout_is_not_negative_cached(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(
            monkeypatch, mcp_tool_cache_ttl_seconds=3600.0, mcp_get_tools_timeout_seconds=0.01, mcp_get_tools_retries=0
        )

        class _FlakyClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _FlakyClient.calls += 1
                if _FlakyClient.calls == 1:
                    await asyncio.sleep(0.05)
                return [SimpleNamespace(name="tool_a")]

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", _FlakyClient),
        ):
            first = asyncio.run(registry.aload_tools(["test_source__tool_a"]))
            second = asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert first == []
        assert [t.name for t in second] == ["tool_a"]
        assert _FlakyClient.calls == 2

    def test_per_source_semaphore_limits_concurrency(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(
            monkeypatch, mcp_tool_cache_ttl_seconds=0.0, mcp_get_tools_timeout_seconds=1.0, mcp_source_max_concurrency=1
        )

        active = 0
        max_active = 0

        class _CountingClient:
            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                await asyncio.sleep(0.02)
                active -= 1
                return [SimpleNamespace(name="tool_a")]

        async def _load_twice():
            await asyncio.gather(
                registry._connect_and_load_async("test_source"),
                registry._connect_and_load_async("test_source"),
            )

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", _CountingClient),
        ):
            asyncio.run(_load_twice())

        assert max_active == 1

    def test_transient_error_retries_then_succeeds(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(
            monkeypatch,
            mcp_tool_cache_ttl_seconds=0.0,
            mcp_get_tools_timeout_seconds=1.0,
            mcp_get_tools_retries=2,
            mcp_get_tools_retry_base_ms=1,
        )

        class _FlakyClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _FlakyClient.calls += 1
                if _FlakyClient.calls == 1:
                    raise RuntimeError("connection reset by peer")
                return [SimpleNamespace(name="tool_a")]

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", _FlakyClient),
        ):
            tools = asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert [t.name for t in tools] == ["tool_a"]
        assert _FlakyClient.calls == 2

    def test_non_retryable_400_error_does_not_retry(self, registry: MCPRegistry, monkeypatch):
        _tune_mcp(
            monkeypatch,
            mcp_tool_cache_ttl_seconds=0.0,
            mcp_get_tools_timeout_seconds=1.0,
            mcp_get_tools_retries=2,
            mcp_get_tools_retry_base_ms=1,
        )

        class _BadRequestClient:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            async def list_tools(self):
                _BadRequestClient.calls += 1
                raise RuntimeError("400 bad request")

        with (
            patch("abt.mcps.interceptors.FilesystemOffloadInterceptor", MagicMock()),
            patch("abt.mcps.adapter.build_mcp_adapter", _BadRequestClient),
        ):
            tools = asyncio.run(registry.aload_tools(["test_source__tool_a"]))

        assert tools == []
        assert _BadRequestClient.calls == 1


class TestAloadToolsWarnings:
    def test_warns_when_configured_tool_missing_from_server(self, registry: MCPRegistry, caplog):
        caplog.set_level(logging.WARNING)

        async def _fake_connect(source_name: str):
            return [SimpleNamespace(name="tool_a")]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__tool_a", "test_source__tool_b"]))

        assert [t.name for t in tools] == ["tool_a"]
        assert "configured tools not available" in caplog.text
        assert "tool_b" in caplog.text


class TestNormalizedToolMatching:
    def test_matches_camel_case_spec_to_snake_case_server_name(self, registry: MCPRegistry, caplog):
        caplog.set_level(logging.INFO)

        async def _fake_connect(source_name: str):
            return [SimpleNamespace(name="get_alerts"), SimpleNamespace(name="get_table")]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__getAlerts", "test_source__getTable"]))

        assert sorted(t.name for t in tools) == ["get_alerts", "get_table"]
        assert any("matched server tool" in rec.message for rec in caplog.records)

    def test_deduplicates_when_spec_and_server_aliases_normalize_same(self, registry: MCPRegistry):
        async def _fake_connect(source_name: str):
            return [SimpleNamespace(name="get_alerts")]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__getAlerts", "test_source__get_alerts"]))

        assert [t.name for t in tools] == ["get_alerts"]

    def test_ambiguous_normalized_match_skips_and_warns(self, registry: MCPRegistry, caplog):
        caplog.set_level(logging.WARNING)

        async def _fake_connect(source_name: str):
            return [
                SimpleNamespace(name="foo_bar"),
                SimpleNamespace(name="foobar"),
            ]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__FooBar"]))

        assert tools == []
        assert "ambiguous normalized tool match" in caplog.text
        assert "configured tools not available" in caplog.text


class TestWildcardToolLoading:
    def test_wildcard_loads_all_server_tools(self, registry: MCPRegistry, caplog):
        caplog.set_level(logging.WARNING)

        async def _fake_connect(source_name: str):
            return [
                SimpleNamespace(name="tool_a"),
                SimpleNamespace(name="tool_b"),
                SimpleNamespace(name="tool_c"),
            ]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__*"]))

        assert sorted(t.name for t in tools) == ["tool_a", "tool_b", "tool_c"]
        assert "configured tools not available" not in caplog.text

    def test_wildcard_overrides_explicit_spec_before(self, registry: MCPRegistry):
        async def _fake_connect(source_name: str):
            return [
                SimpleNamespace(name="tool_a"),
                SimpleNamespace(name="tool_b"),
                SimpleNamespace(name="tool_c"),
            ]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__tool_a", "test_source__*"]))

        assert sorted(t.name for t in tools) == ["tool_a", "tool_b", "tool_c"]

    def test_wildcard_overrides_explicit_spec_after(self, registry: MCPRegistry):
        async def _fake_connect(source_name: str):
            return [
                SimpleNamespace(name="tool_a"),
                SimpleNamespace(name="tool_b"),
                SimpleNamespace(name="tool_c"),
            ]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__*", "test_source__tool_a"]))

        assert sorted(t.name for t in tools) == ["tool_a", "tool_b", "tool_c"]

    def test_wildcard_for_one_source_keeps_filtering_on_other(self, registry: MCPRegistry):
        registry.register(
            MCPSourceConfig(
                name="other",
                transport="http",
                client_config={"transport": "http", "url": "https://other.example.com/mcp/"},
            )
        )

        async def _fake_connect(source_name: str):
            if source_name == "test_source":
                return [SimpleNamespace(name="tool_a"), SimpleNamespace(name="tool_b")]
            return [SimpleNamespace(name="specific"), SimpleNamespace(name="unrelated")]

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__*", "other__specific"]))

        assert sorted(t.name for t in tools) == ["specific", "tool_a", "tool_b"]

    def test_wildcard_empty_server_list_returns_empty_without_warning(self, registry: MCPRegistry, caplog):
        caplog.set_level(logging.WARNING)

        async def _fake_connect(source_name: str):
            return []

        registry._connect_and_load_async = _fake_connect
        tools = asyncio.run(registry.aload_tools(["test_source__*"]))

        assert tools == []
        assert "configured tools not available" not in caplog.text

    def test_wildcard_unknown_source_raises(self, registry: MCPRegistry):
        with pytest.raises(ValueError, match="Unknown source"):
            registry._parse_spec("nonexistent__*")
