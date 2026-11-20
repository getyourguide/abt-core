"""MCP tool discovery across registered sources (docs / doctor)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from abt.log import get_logger
from abt.mcps.error_policy import extract_root_cause, is_auth_or_hard_client_error

if TYPE_CHECKING:
    from abt.mcps.registry import MCPRegistry
    from abt.mcps.tool_loader import McpToolLoader

logger = get_logger(__name__)


class DiscoveredTools(dict[str, list[dict[str, str]]]):
    """``{source: [{"name": ..., "description": ...}]}``. A source whose tools could not be listed maps to ``[]``
    and is named in :attr:`failures`, so a caller can tell it from a server that exposes no tools."""

    def __init__(
        self, rows: Iterable[tuple[str, list[dict[str, str]]]] = (), *, failures: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(rows)
        #: ``{source: reason}`` for every source whose discovery failed.
        self.failures = dict(failures or {})


class McpDiscovery:
    """Discovers tool names/descriptions per MCP source."""

    def __init__(self, registry: MCPRegistry, tool_loader: McpToolLoader) -> None:
        self._registry = registry
        self._tool_loader = tool_loader

    async def discover_all_tools(self, *, only: frozenset[str] | None = None) -> DiscoveredTools:
        from abt.runtime.effective_config import resolve_effective_mcp_settings

        eff = resolve_effective_mcp_settings()
        timeout_s = float(eff.mcp_get_tools_timeout_seconds)
        retries = max(0, int(eff.mcp_get_tools_retries))
        retry_base_ms = max(1, int(eff.mcp_get_tools_retry_base_ms))

        async def _discover_one(source_name: str) -> tuple[str, list[dict[str, str]], str | None]:
            from abt.mcps import adapter as mcp_adapter

            try:
                source = self._registry._resolve(source_name)
            except Exception as exc:
                logger.warning(
                    "Skipping MCP tool discovery for source %r due to configuration load/resolve failure",
                    source_name,
                    exc_info=True,
                )
                return source_name, [], f"configuration could not be loaded: {exc}"

            client_cfg = dict(source.client_config)
            try:
                client = mcp_adapter.build_mcp_adapter(client_cfg)
                tools = await self._tool_loader.get_tools_with_retry(
                    client=client,
                    source_name=source.name,
                    timeout_s=timeout_s,
                    retries=retries,
                    retry_base_ms=retry_base_ms,
                    action="discovery",
                )
            except TimeoutError:
                logger.warning(
                    "%s: timed out while discovering tools (timeout=%.2fs)",
                    source_name,
                    timeout_s,
                )
                return source_name, [], f"timed out after {timeout_s:.2f}s"
            except Exception as exc:
                root = extract_root_cause(exc)
                auth_err, hard_client_err = is_auth_or_hard_client_error(root)
                env_hint = f" (env: {', '.join(sorted(source.env_var_names))})" if source.env_var_names else ""
                if auth_err:
                    logger.error(
                        "%s: authentication/authorization error while discovering tools — %s: %s%s",
                        source_name,
                        type(root).__name__,
                        root,
                        env_hint,
                    )
                elif hard_client_err:
                    logger.error(
                        "%s: non-retryable MCP client error while discovering tools — %s: %s%s",
                        source_name,
                        type(root).__name__,
                        root,
                        env_hint,
                    )
                else:
                    # Unclassified failure — keep the traceback. Auth/hard-client errors are
                    # expected/repeatable and don't need one; an unknown failure mode does.
                    logger.error(
                        "%s: failed to discover MCP tools — %s: %s%s",
                        source_name,
                        type(root).__name__,
                        root,
                        env_hint,
                        exc_info=True,
                    )
                return source_name, [], f"{type(root).__name__}: {root}{env_hint}"

            rows: list[dict[str, str]] = []
            for tool in tools:
                tool_name = str(getattr(tool, "name", "")).strip()
                if not tool_name:
                    continue
                rows.append(
                    {
                        "name": tool_name,
                        "description": str(getattr(tool, "description", "") or "").strip(),
                    }
                )
            rows.sort(key=lambda row: row["name"])
            return source_name, rows, None

        names = sorted(only) if only is not None else self._registry.source_names
        results = await asyncio.gather(*[_discover_one(n) for n in names])
        return DiscoveredTools(
            ((name, rows) for name, rows, _ in results),
            failures={name: reason for name, _, reason in results if reason is not None},
        )
