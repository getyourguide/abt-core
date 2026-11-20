"""MCP connection, retry, and tool loading (used by :class:`~abt.mcps.registry.MCPRegistry`)."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING, Any

import orjson
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)

from abt.exceptions import EnvVarResolutionError
from abt.infra.concurrency import cap_by_threads_budget
from abt.log import get_logger
from abt.mcps import adapter as mcp_adapter
from abt.mcps.error_policy import (
    extract_root_cause,
    is_auth_or_hard_client_error,
    is_retryable_mcp_error,
    log_retry_before_sleep,
)
from abt.mcps.interceptors import FilesystemOffloadInterceptor

if TYPE_CHECKING:
    from abt.mcps.registry import MCPRegistry

logger = get_logger(__name__)


def client_config_fingerprint(client_config: dict[str, Any]) -> str:
    """Stable 16-char hex hash of MCP client config; used to invalidate the tool cache."""
    payload = orjson.dumps(client_config, option=orjson.OPT_SORT_KEYS, default=str)
    return hashlib.sha256(payload).hexdigest()[:16]


class McpToolLoader:
    """Loads tools from one MCP source with retries, cache coordination, and semaphores."""

    def __init__(self, registry: MCPRegistry) -> None:
        self._registry = registry

    async def get_tools_with_retry(
        self,
        *,
        client: Any,
        source_name: str,
        timeout_s: float,
        retries: int,
        retry_base_ms: int,
        action: str,
    ) -> list[Any]:
        wait_strategy = wait_exponential(
            multiplier=retry_base_ms / 1000.0,
            min=retry_base_ms / 1000.0,
        ) + wait_random(0, retry_base_ms / 1000.0)
        retrier = AsyncRetrying(
            reraise=True,
            stop=stop_after_attempt(retries + 1),
            wait=wait_strategy,
            # Root-cause first: the MCP client raises via an anyio TaskGroup, so a
            # single 401/403 surfaces here wrapped in an ExceptionGroup — classifying the wrapper
            # itself always looks "unknown" and burns the full retry budget on a permanent failure.
            retry=retry_if_exception(
                lambda exc: isinstance(exc, TimeoutError) or is_retryable_mcp_error(extract_root_cause(exc))
            ),
            before_sleep=lambda state: log_retry_before_sleep(state, source_name=source_name, action=action),
        )
        async for attempt in retrier:
            with attempt:
                if timeout_s > 0:
                    return list(await asyncio.wait_for(client.list_tools(), timeout=timeout_s))
                return list(await client.list_tools())
        return []

    async def connect_and_load_async(self, source_name: str) -> list[Any] | None:
        unset: list[str] = []
        try:
            source = self._registry._resolve(source_name, missing=unset)
        except Exception:
            logger.warning(
                "Skipping MCP tools for source %r due to configuration load/resolve failure",
                source_name,
                exc_info=True,
            )
            return None
        if unset:
            # An offline compile lets an unset credential through, so this is where a run that needs the source stops.
            raise EnvVarResolutionError(
                f"MCP source {source_name!r}: env_var: not set and no default was given: "
                f"{', '.join(sorted(set(unset)))}.",
                code="E_ENV_VAR_MISSING",
            )
        client_cfg = dict(source.client_config)
        fingerprint = client_config_fingerprint(client_cfg)
        from abt.runtime.effective_config import resolve_effective_mcp_settings

        eff = resolve_effective_mcp_settings()
        # sanitize_schemas is baked into the cached tool objects (mutated in place
        # below), so it must be part of the cache key — otherwise an invocation
        # with the setting off can be served another invocation's sanitized tools.
        cache_key = (source_name, fingerprint, eff.sanitize_schemas)
        ttl = float(eff.mcp_tool_cache_ttl_seconds)
        cache = self._registry._ensure_cache(ttl)
        timeout_s = float(eff.mcp_get_tools_timeout_seconds)
        source_limit = cap_by_threads_budget(int(eff.mcp_source_max_concurrency))
        source_sem = self._registry._get_source_semaphore(source_name, source_limit)
        retries = max(0, int(eff.mcp_get_tools_retries))
        retry_base_ms = max(1, int(eff.mcp_get_tools_retry_base_ms))

        if cache is not None and cache_key in cache:
            logger.debug("MCP cache hit for %s", source_name)
            from abt.infra.observability.hooks import record_mcp_cache_event

            record_mcp_cache_event(source=source_name, hit=True)
            return cache[cache_key]

        async with source_sem:
            if cache is not None and cache_key in cache:
                from abt.infra.observability.hooks import record_mcp_cache_event

                record_mcp_cache_event(source=source_name, hit=True)
                return cache[cache_key]

            if cache is not None:
                from abt.infra.observability.hooks import record_mcp_cache_event

                record_mcp_cache_event(source=source_name, hit=False)
            load_started = time.monotonic()

            try:
                client = mcp_adapter.build_mcp_adapter(client_cfg)
                tools = await self.get_tools_with_retry(
                    client=client,
                    source_name=source.name,
                    timeout_s=timeout_s,
                    retries=retries,
                    retry_base_ms=retry_base_ms,
                    action="load",
                )
            except TimeoutError:
                logger.warning(
                    "%s: timed out while loading tools (timeout=%.2fs)",
                    source_name,
                    timeout_s,
                )
                return []
            except Exception as exc:
                root = extract_root_cause(exc)
                auth_err, hard_client_err = is_auth_or_hard_client_error(root)
                env_hint = f" (env: {', '.join(sorted(source.env_var_names))})" if source.env_var_names else ""
                if auth_err:
                    logger.error(
                        "%s: authentication/authorization error while loading tools — %s: %s%s",
                        source_name,
                        type(root).__name__,
                        root,
                        env_hint,
                    )
                elif hard_client_err:
                    logger.error(
                        "%s: non-retryable MCP client error — %s: %s%s",
                        source_name,
                        type(root).__name__,
                        root,
                        env_hint,
                    )
                else:
                    # Unclassified failure — keep the traceback. Auth/hard-client errors are
                    # expected/repeatable and don't need one; an unknown failure mode does.
                    logger.error(
                        "Failed to load %s tools — %s: %s%s",
                        source_name,
                        type(root).__name__,
                        root,
                        env_hint,
                        exc_info=True,
                    )
                if cache is not None:
                    cache[cache_key] = []
                return []

            offload = FilesystemOffloadInterceptor()
            for tool in tools:
                offload.wrap(tool)
                if eff.sanitize_schemas:
                    _sanitize_tool_schema(tool)
            logger.info("Loaded %d %s tools from MCP server", len(tools), source_name)
            from abt.infra.observability.hooks import record_mcp_load_event

            record_mcp_load_event(
                source=source_name,
                elapsed_seconds=max(0.0, time.monotonic() - load_started),
                tool_count=len(tools),
            )
            if cache is not None:
                cache[cache_key] = tools
            return tools


def _set_additional_properties_false(schema: dict) -> None:
    """Recursively set ``additionalProperties: false`` on object-type schemas.

    Bedrock's constrained-decoding grammar explodes when tool schemas contain
    ``additionalProperties: true`` (which means "any JSON object"). Many MCP
    servers leave it as the JSON-Schema default. Normalizing to ``false`` at
    load time prevents grammar-size errors regardless of the LLM provider.

    Mirrors ``langchain_aws.chat_models.bedrock_converse._set_additional_properties_false``
    which only covers ``output_config`` schemas but not tool schemas. Upstream still
    keeps this helper private as of langchain-aws 1.5.0 — keep local until exported.
    """
    if schema.get("type") == "object" or "properties" in schema:
        schema["additionalProperties"] = False
        for prop in (schema.get("properties") or {}).values():
            if isinstance(prop, dict):
                _set_additional_properties_false(prop)
    if "items" in schema and isinstance(schema["items"], dict):
        _set_additional_properties_false(schema["items"])
    for keyword in ("$defs", "definitions"):
        for defn in (schema.get(keyword) or {}).values():
            if isinstance(defn, dict):
                _set_additional_properties_false(defn)
    for keyword in ("allOf", "anyOf", "oneOf"):
        for sub in schema.get(keyword) or []:
            if isinstance(sub, dict):
                _set_additional_properties_false(sub)


def _sanitize_tool_schema(tool: Any) -> None:
    """Normalize a loaded MCP tool's ``args_schema`` for Bedrock compatibility."""
    schema = getattr(tool, "args_schema", None)
    if isinstance(schema, dict):
        _set_additional_properties_false(schema)
