"""Unit tests for MCP tool loading helpers."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from abt.exceptions import EnvVarResolutionError
from abt.mcps.registry import MCPRegistry, MCPSourceConfig
from abt.mcps.tool_loader import McpToolLoader, _sanitize_tool_schema, _set_additional_properties_false


def _source(name: str = "github", *, url: str = "https://example.com/mcp") -> MCPSourceConfig:
    return MCPSourceConfig(
        name=name,
        transport="http",
        client_config={"url": url},
    )


@pytest.fixture
def registry() -> MCPRegistry:
    reg = MCPRegistry()
    reg.register(_source())
    return reg


@pytest.mark.asyncio
async def test_connect_and_load_async_cache_miss_records_event(
    monkeypatch: pytest.MonkeyPatch, registry: MCPRegistry
) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.infra.observability import reset_metrics_for_tests, snapshot_metrics

    reset_metrics_for_tests()
    tool = SimpleNamespace(
        name="search",
        args_schema={"type": "object", "properties": {}},
        handle_tool_error=False,
    )

    class _FakeClient:
        async def list_tools(self) -> list[object]:
            return [tool]

    loader = McpToolLoader(registry)
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_FakeClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
    ):
        mock_settings.return_value = SimpleNamespace(
            mcp_tool_cache_ttl_seconds=60,
            mcp_get_tools_timeout_seconds=1,
            mcp_source_max_concurrency=1,
            mcp_get_tools_retries=0,
            mcp_get_tools_retry_base_ms=1,
            sanitize_schemas=True,
            min_offload_chars=4000,
        )
        out = await loader.connect_and_load_async("github")
    assert out is not None
    snap = snapshot_metrics()
    assert snap.counters.get("abt.mcp.cache.miss") == 1
    assert snap.counters.get("abt.mcp.load") == 1


@pytest.mark.asyncio
async def test_connect_and_load_async_cache_key_includes_sanitize_flag(registry: MCPRegistry) -> None:
    """Regression: differing `sanitize_schemas` must not share a cache entry —
    otherwise whichever invocation loads a source first decides sanitization for
    every later invocation sharing the same registry, regardless of its own setting.
    """
    tool_run_1 = SimpleNamespace(name="search", args_schema={"type": "object", "properties": {}})
    tool_run_2 = SimpleNamespace(name="search", args_schema={"type": "object", "properties": {}})
    responses = iter([[tool_run_1], [tool_run_2]])

    class _FakeClient:
        async def list_tools(self) -> list[object]:
            return next(responses)

    loader = McpToolLoader(registry)
    base_settings = {
        "mcp_tool_cache_ttl_seconds": 60,
        "mcp_get_tools_timeout_seconds": 1,
        "mcp_source_max_concurrency": 1,
        "mcp_get_tools_retries": 0,
        "mcp_get_tools_retry_base_ms": 1,
        "min_offload_chars": 4000,
    }
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_FakeClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
    ):
        mock_settings.return_value = SimpleNamespace(sanitize_schemas=True, **base_settings)
        out_true = await loader.connect_and_load_async("github")

        mock_settings.return_value = SimpleNamespace(sanitize_schemas=False, **base_settings)
        out_false = await loader.connect_and_load_async("github")

    assert out_true[0].args_schema.get("additionalProperties") is False
    assert "additionalProperties" not in out_false[0].args_schema


@pytest.mark.asyncio
async def test_connect_and_load_async_fails_on_missing_env_var(
    registry: MCPRegistry, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source whose config references an unset, default-less env_var() is never connected: the load fails."""
    monkeypatch.delenv("MISSING_TOOL_LOADER_VAR", raising=False)
    json_path = tmp_path / "broken.json"
    json_path.write_text('{"type": "http", "url": "https://x/{{ env_var(\'MISSING_TOOL_LOADER_VAR\') }}/mcp"}')
    registry.register_path("broken", json_path)

    loader = McpToolLoader(registry)
    with pytest.raises(EnvVarResolutionError, match="MCP source 'broken'.*MISSING_TOOL_LOADER_VAR"):
        await loader.connect_and_load_async("broken")


@pytest.mark.asyncio
async def test_connect_and_load_async_resolve_failure(registry: MCPRegistry) -> None:
    loader = McpToolLoader(registry)
    out = await loader.connect_and_load_async("missing-source")
    assert out is None


@pytest.mark.asyncio
async def test_connect_and_load_async_records_load_metrics(
    monkeypatch: pytest.MonkeyPatch, registry: MCPRegistry
) -> None:
    monkeypatch.setenv("ABT_OBSERVABILITY", "1")
    from abt.infra.observability import reset_metrics_for_tests, snapshot_metrics

    reset_metrics_for_tests()
    tool = SimpleNamespace(name="search", args_schema={"type": "object", "properties": {}}, handle_tool_error=False)

    class _FakeClient:
        async def list_tools(self) -> list[object]:
            return [tool]

    loader = McpToolLoader(registry)
    with patch("abt.mcps.adapter.build_mcp_adapter", return_value=_FakeClient()):
        out = await loader.connect_and_load_async("github")
    assert out is not None
    assert len(out) == 1
    assert snapshot_metrics().counters.get("abt.mcp.load") == 1


@pytest.mark.asyncio
async def test_connect_and_load_async_timeout_returns_empty(registry: MCPRegistry) -> None:
    class _SlowClient:
        async def list_tools(self) -> list[object]:
            await asyncio.sleep(0.05)
            return []

    loader = McpToolLoader(registry)
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_SlowClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
    ):
        mock_settings.return_value = SimpleNamespace(
            mcp_tool_cache_ttl_seconds=0,
            mcp_get_tools_timeout_seconds=0.001,
            mcp_source_max_concurrency=1,
            mcp_get_tools_retries=0,
            mcp_get_tools_retry_base_ms=1,
            sanitize_schemas=False,
            min_offload_chars=4000,
        )
        out = await loader.connect_and_load_async("github")
    assert out == []


@pytest.mark.asyncio
async def test_connect_and_load_async_auth_error_cached(registry: MCPRegistry) -> None:
    class _AuthClient:
        async def list_tools(self) -> list[object]:
            raise PermissionError("401 unauthorized")

    loader = McpToolLoader(registry)
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_AuthClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
    ):
        mock_settings.return_value = SimpleNamespace(
            mcp_tool_cache_ttl_seconds=60,
            mcp_get_tools_timeout_seconds=1,
            mcp_source_max_concurrency=1,
            mcp_get_tools_retries=0,
            mcp_get_tools_retry_base_ms=1,
            sanitize_schemas=False,
            min_offload_chars=4000,
        )
        out = await loader.connect_and_load_async("github")
    assert out == []


@pytest.mark.asyncio
async def test_connect_and_load_async_exception_group_auth_error_does_not_retry(registry: MCPRegistry) -> None:
    """Regression: langchain_mcp_adapters raises via an anyio TaskGroup, so a permanent
    401 surfaces wrapped in an ``ExceptionGroup``. The retry predicate must root-cause it
    first — otherwise the wrapper looks unclassifiable and the full retry budget (here: 3
    attempts) gets burned on a failure that will never succeed."""
    calls = 0

    class _AuthClient:
        async def list_tools(self) -> list[object]:
            nonlocal calls
            calls += 1
            request = httpx.Request("POST", "https://example.com/mcp")
            response = httpx.Response(401, request=request)
            inner = httpx.HTTPStatusError("unauthorized", request=request, response=response)
            raise ExceptionGroup("unhandled errors in a TaskGroup", [inner])

    loader = McpToolLoader(registry)
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_AuthClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
    ):
        mock_settings.return_value = SimpleNamespace(
            mcp_tool_cache_ttl_seconds=0,
            mcp_get_tools_timeout_seconds=1,
            mcp_source_max_concurrency=1,
            mcp_get_tools_retries=2,
            mcp_get_tools_retry_base_ms=1,
            sanitize_schemas=False,
            min_offload_chars=4000,
        )
        out = await loader.connect_and_load_async("github")
    assert out == []
    assert calls == 1


@pytest.mark.asyncio
async def test_connect_and_load_async_logs_env_hint_for_auth_error(
    registry: MCPRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    registry.register(
        MCPSourceConfig(
            name="withenv",
            transport="http",
            client_config={"url": "https://example.com/mcp"},
            env_var_names=frozenset({"MMI_TOKEN"}),
        )
    )

    class _AuthClient:
        async def list_tools(self) -> list[object]:
            raise PermissionError("401 unauthorized")

    loader = McpToolLoader(registry)
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_AuthClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
        caplog.at_level(logging.ERROR),
    ):
        mock_settings.return_value = SimpleNamespace(
            mcp_tool_cache_ttl_seconds=0,
            mcp_get_tools_timeout_seconds=1,
            mcp_source_max_concurrency=1,
            mcp_get_tools_retries=0,
            mcp_get_tools_retry_base_ms=1,
            sanitize_schemas=False,
            min_offload_chars=4000,
        )
        await loader.connect_and_load_async("withenv")
    assert "(env: MMI_TOKEN)" in caplog.text


@pytest.mark.asyncio
async def test_connect_and_load_async_unclassified_error_keeps_traceback(
    registry: MCPRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """Unlike auth/hard-client errors (expected, repeatable), an unclassified failure is
    unexpected — losing the traceback there removes the one thing that would help debug it."""

    class _WeirdClient:
        async def list_tools(self) -> list[object]:
            raise RuntimeError("something we've never seen before")

    loader = McpToolLoader(registry)
    with (
        patch("abt.mcps.adapter.build_mcp_adapter", return_value=_WeirdClient()),
        patch("abt.runtime.effective_config.resolve_effective_mcp_settings") as mock_settings,
        caplog.at_level(logging.ERROR),
    ):
        mock_settings.return_value = SimpleNamespace(
            mcp_tool_cache_ttl_seconds=0,
            mcp_get_tools_timeout_seconds=1,
            mcp_source_max_concurrency=1,
            mcp_get_tools_retries=0,
            mcp_get_tools_retry_base_ms=1,
            sanitize_schemas=False,
            min_offload_chars=4000,
        )
        await loader.connect_and_load_async("github")
    # abt's structlog bridge renders exc_info into a custom `exception` attribute
    # (see abt.log.get_logger), not the stdlib `LogRecord.exc_info` tuple.
    assert any("Traceback" in getattr(r, "exception", "") for r in caplog.records)


@pytest.mark.asyncio
async def test_get_tools_with_retry_no_timeout(registry: MCPRegistry) -> None:
    client = MagicMock()
    client.list_tools = AsyncMock(return_value=[SimpleNamespace(name="t1")])
    loader = McpToolLoader(registry)
    tools = await loader.get_tools_with_retry(
        client=client,
        source_name="github",
        timeout_s=0,
        retries=0,
        retry_base_ms=1,
        action="load",
    )
    assert len(tools) == 1


def test_set_additional_properties_false_recurses_nested_schema() -> None:
    schema = {
        "type": "object",
        "properties": {
            "nested": {
                "type": "object",
                "properties": {"x": {"type": "string"}},
            }
        },
        "items": {"type": "object"},
        "allOf": [{"type": "object", "properties": {"y": {"type": "integer"}}}],
    }
    _set_additional_properties_false(schema)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["nested"]["additionalProperties"] is False


def test_sanitize_tool_schema_updates_args_schema() -> None:
    tool = SimpleNamespace(args_schema={"type": "object", "properties": {"q": {"type": "string"}}})
    _sanitize_tool_schema(tool)
    assert tool.args_schema["additionalProperties"] is False
