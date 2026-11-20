"""MCP tool-source registry.

Provides a single entry point for loading tools from any registered MCP source.
Tools are referenced using ``source__tool_name`` spec syntax, or ``source__*`` to load
every tool exposed by that source:

- ``"github__search_code"``    — one specific tool from the github source
- ``"montecarlo__getTable"``   — one tool from monte carlo
- ``"github__*"``              — all tools from the github source

Sources are defined as JSON files under ``mcps/`` (default; see ``paths.mcps``). When
``configure_mcp_sources()`` runs (e.g. during compile or ``AgentBuildTool`` setup), every
``.json`` file in that directory is registered; parsing, validation, and ``env_var(...)``
resolution run lazily on first use of that source.

Usage::

    from pathlib import Path

    from abt.mcps.registry import mcp_registry

    # Resolve from an absolute project root (same default as
    # ``ProjectContext.run_results_dir``: ``<workspace>/target/run_results``).
    project_root = Path("/path/to/your/abt/project").resolve()
    run_results_dir = project_root / "target" / "run_results"

    tools = await mcp_registry.aload_tools(
        ["github__search_code", "montecarlo__getTable"],
        run_results_dir=run_results_dir,
    )

    # All tools from a single source (wildcard):
    tools = await mcp_registry.aload_tools(["github__*"])
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from cachetools import TTLCache

from abt.exceptions import EnvVarResolutionError
from abt.infra._middleware_bridge import normalize_tool_key
from abt.infra.run_sync import run_coro_sync
from abt.log import get_logger
from abt.mcps.discovery import DiscoveredTools, McpDiscovery
from abt.mcps.tool_loader import McpToolLoader

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class MCPSourceConfig:
    """Declaration of one MCP tool source (http or stdio)."""

    name: str
    transport: str
    client_config: dict
    env_var_names: frozenset[str] = field(default_factory=frozenset)
    #: ``url`` as written in the source file, ``env_var()`` calls unrendered. Docs and the manifest show only this
    #: (empty: no url shown), never ``client_config["url"]``: the resolved URL can carry a credential.
    url_template: str = ""


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class MCPRegistry:
    """Central registry for MCP tool sources.

    Register sources once, then load any combination of tools by spec.
    The registry caches loaded tools per (source, workspace, config fingerprint) with a TTL
    to avoid repeated ``get_tools`` calls on long-lived processes and warm serverless instances;
    env/JSON changes change the fingerprint and miss the cache. Call :meth:`clear_cache` to
    drop all entries in-process. Set ``mcp_tool_cache_ttl_seconds`` to 0 to disable caching.
    """

    def __init__(self) -> None:
        self._sources: dict[str, MCPSourceConfig | Path] = {}
        # key: (source_name, config_fingerprint, sanitize_schemas)
        self._cache: TTLCache[tuple[str, str, bool], list] | None = None
        self._cache_ttl_seconds: float | None = None
        self._cache_timer = time.monotonic
        # source_name -> (configured_limit, semaphore)
        self._source_semaphores: dict[str, tuple[int, asyncio.Semaphore]] = {}
        self._tool_loader = McpToolLoader(self)
        self._discovery = McpDiscovery(self, self._tool_loader)

    # -- registration -------------------------------------------------------

    def register(self, source: MCPSourceConfig) -> None:
        """Register (or replace) a fully resolved MCP source (e.g. in tests)."""
        self._sources[source.name] = source

    def register_path(self, name: str, path: Path) -> None:
        """Register a source by JSON path; resolved on first use."""
        expected_name = path.stem.strip()
        if name != expected_name:
            raise ValueError(
                f"register_path name mismatch: provided name {name!r} does not match "
                f"filename stem {expected_name!r} for path {path}"
            )
        self._sources[name] = path

    @property
    def source_names(self) -> list[str]:
        """Sorted list of registered source names."""
        return sorted(self._sources)

    def list_mcp_sources_for_docs(self) -> list[dict[str, str]]:
        """Return static metadata for each registered source (for docs generation)."""
        resolved = self._resolve_all()
        results: list[dict[str, str]] = []
        for name in sorted(resolved):
            entry = resolved[name]
            results.append(
                {
                    "name": entry.name,
                    "url": entry.url_template,
                    "transport": entry.transport,
                }
            )
        return results

    @staticmethod
    def _norm_tool_key(name: str) -> str:
        """Lowercase alphanumerics only — aligns camelCase, snake_case, kebab-case spellings."""
        return normalize_tool_key(name)

    @classmethod
    def _select_tools_for_specs(
        cls,
        source_name: str,
        source_tools: list,
        tool_filter: set[str],
    ) -> tuple[list, list[str]]:
        """Map agent specs to loaded tools; exact name first, then unique normalized match."""
        by_name = {t.name: t for t in source_tools}
        key_to_names: dict[str, list[str]] = {}
        for n in by_name:
            key_to_names.setdefault(cls._norm_tool_key(n), []).append(n)

        selected: list = []
        missing: list[str] = []
        seen_server_names: set[str] = set()
        for req in sorted(tool_filter):
            if req in by_name:
                t = by_name[req]
                if t.name in seen_server_names:
                    continue
                selected.append(t)
                seen_server_names.add(t.name)
                continue
            cand = key_to_names.get(cls._norm_tool_key(req), [])
            if len(cand) == 1:
                name = cand[0]
                t = by_name[name]
                if name in seen_server_names:
                    continue
                logger.info(
                    "%s: MCP tool spec %r matched server tool %r (normalized identifier)",
                    source_name,
                    req,
                    name,
                )
                selected.append(t)
                seen_server_names.add(name)
            elif len(cand) > 1:
                logger.warning(
                    "%s: ambiguous normalized tool match for spec %r among %s (skipping)",
                    source_name,
                    req,
                    cand,
                )
                missing.append(req)
            else:
                missing.append(req)
        return selected, missing

    # -- loading ------------------------------------------------------------

    async def aload_tools(self, specs: list[str]) -> list:
        """Load tools matching the given specs (async; use inside a running event loop).

        Each spec is ``"source__tool_name"`` or ``"source__*"`` to load every tool the
        source exposes.  Tools from the same source are fetched in a single MCP connection.
        The offload directory is resolved at call time from
        :func:`~abt.infra.io.workspace.get_agent_run_dir` via the interceptor.
        """
        # None sentinel means "all tools from this source" (wildcard wins over any explicit names)
        needed: dict[str, set[str] | None] = {}
        for spec in specs:
            source, tool = self._parse_spec(spec)
            if tool == "*":
                needed[source] = None
            elif needed.get(source, "missing") is None:
                # Wildcard already registered for this source; explicit name is redundant.
                continue
            else:
                needed.setdefault(source, set()).add(tool)

        source_names = list(needed.keys())
        batches = await self._load_sources(source_names)

        result: list = []
        for source_name, source_tools in zip(source_names, batches, strict=True):
            if source_tools is None:
                # Source configuration failed to resolve/load; skip tool-missing noise.
                continue
            tool_filter = needed[source_name]
            if tool_filter is None:
                result.extend(source_tools)
                logger.info(
                    "%s: wildcard spec — loaded all %d tools from MCP server",
                    source_name,
                    len(source_tools),
                )
                continue
            selected, missing = self._select_tools_for_specs(source_name, source_tools, tool_filter)
            if missing:
                logger.warning(
                    "%s: configured tools not available from MCP server: %s",
                    source_name,
                    ", ".join(missing),
                )
            result.extend(selected)
        return result

    async def _load_sources(self, source_names: list[str]) -> list[list[Any] | None]:
        """Connect to every source concurrently; a source with unset ``env_var()`` values fails the whole load.

        All such sources go into one error, so a run is fixed in one pass rather than one variable per attempt.
        """
        outcomes = await asyncio.gather(
            *[self._connect_and_load_async(name) for name in source_names], return_exceptions=True
        )
        unset = [o for o in outcomes if isinstance(o, EnvVarResolutionError)]
        for outcome in outcomes:
            if isinstance(outcome, BaseException) and outcome not in unset:
                raise outcome
        if unset:
            raise EnvVarResolutionError("\n".join(e.message for e in unset), code="E_ENV_VAR_MISSING")
        return cast("list[list[Any] | None]", outcomes)

    # -- validation ---------------------------------------------------------

    def validate_specs(self, specs: list[str]) -> list[str]:
        """Return human-readable errors for invalid specs (empty list = all valid)."""
        errors: list[str] = []
        for spec in specs:
            try:
                # Keep _parse_spec as the single source of truth for spec validation.
                self._parse_spec(spec)
            except ValueError as exc:
                errors.append(str(exc))
        return errors

    def validate_sources_strict(self, *, only: frozenset[str] | None = None) -> None:
        """Resolve source configs and fail on any resolution error.

        *only* restricts validation to that subset of registered source names
        (e.g. the ones a compile selector's agents actually reference); ``None``
        (default) validates every registered source, same as before *only* existed.
        """
        self._validate_sources(only, tolerate_unset_env=False)

    def validate_sources_lax(self, *, only: frozenset[str] | None = None) -> dict[str, list[str]]:
        """Like :meth:`validate_sources_strict`, but an unset ``env_var()`` does not fail.

        Returns ``{source: [unset variable names]}`` for the sources that could not be fully resolved. Every
        other problem (invalid JSON, unknown keys, bad transport, malformed template) still raises: it does not
        depend on the environment. For commands that never connect, so never need the credentials.
        """
        return self._validate_sources(only, tolerate_unset_env=True)

    def _validate_sources(self, only: frozenset[str] | None, *, tolerate_unset_env: bool) -> dict[str, list[str]]:
        errors: list[str] = []
        unresolved: dict[str, list[str]] = {}
        for name in sorted(only) if only is not None else sorted(self._sources):
            missing: list[str] | None = [] if tolerate_unset_env else None
            try:
                self._resolve(name, missing=missing)
            except Exception as exc:
                errors.append(f"{name}: {exc}")
                continue
            if missing:
                unresolved[name] = sorted(set(missing))
        if errors:
            raise ValueError("MCP source validation failed:\n- " + "\n- ".join(errors))
        return unresolved

    def declared_env_var_names(self, names: Iterable[str]) -> frozenset[str]:
        """Env var names the given (already-registered) sources reference, unresolved.

        Safe to call before any of *names*' credentials are set — reads the raw
        JSON text (or an already-resolved config's cached names) without
        substituting or validating anything.
        """
        from abt.mcps.json_loader import declared_env_var_names as _declared_from_path

        out: set[str] = set()
        for name in names:
            entry = self._sources.get(name)
            if isinstance(entry, MCPSourceConfig):
                out |= entry.env_var_names
            elif isinstance(entry, Path):
                out |= _declared_from_path(entry)
        return frozenset(out)

    # -- cache management ---------------------------------------------------

    def clear_cache(self) -> None:
        """Drop cached MCP tool lists. Does not unload resolved source configs."""
        if self._cache is not None:
            self._cache.clear()

    def clear_sources(self) -> None:
        """Drop registered MCP sources and per-source semaphores."""
        self._sources.clear()
        self._source_semaphores.clear()

    def reset(self) -> None:
        """Reset registry state (sources, cache, semaphores)."""
        self.clear_sources()
        self.clear_cache()

    async def adiscover_all_tools(self, *, only: frozenset[str] | None = None) -> DiscoveredTools:
        """Discover available MCP tools for registered sources (``only``, else every source).

        A source that fails maps to ``[]`` and is named in the result's ``failures``.
        """
        return await self._discovery.discover_all_tools(only=only)

    async def aprefetch_all_sources(self, *, timeout_seconds: float = 30.0, only: frozenset[str] | None = None) -> None:
        """Warm the MCP tool cache for registered sources (live compile).

        *only* restricts prefetch to that subset of registered source names;
        ``None`` (default) prefetches every registered source, same as before
        *only* existed. Individual source failures are logged and skipped
        (non-fatal). The entire prefetch is bounded by *timeout_seconds* to
        avoid blocking compile.
        """
        names = sorted(only) if only is not None else sorted(self._sources)
        if not names:
            return
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    *[self._connect_and_load_async(name) for name in names],
                    return_exceptions=True,
                ),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            logger.warning(
                "MCP prefetch timed out after %.0fs (%d source(s)); tools will load lazily on first use",
                timeout_seconds,
                len(names),
            )
            return
        for name, result in zip(names, results, strict=True):
            if isinstance(result, Exception):
                logger.warning(
                    "MCP prefetch failed for %r (non-fatal): %s",
                    name,
                    result,
                    exc_info=(type(result), result, result.__traceback__),
                )

    def prefetch_all_sources(self, *, timeout_seconds: float = 30.0, only: frozenset[str] | None = None) -> None:
        """Synchronous wrapper around :meth:`aprefetch_all_sources`."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            run_coro_sync(
                lambda: self.aprefetch_all_sources(timeout_seconds=timeout_seconds, only=only),
                err_if_loop=(
                    "MCPRegistry.prefetch_all_sources() cannot be used with a running event loop; "
                    "use await mcp_registry.aprefetch_all_sources() instead."
                ),
            )
            return
        logger.debug("Skipping MCP prefetch — event loop already running; tools will load lazily on first use")

    def discover_all_tools(self, *, only: frozenset[str] | None = None) -> DiscoveredTools:
        """Synchronous wrapper around :meth:`adiscover_all_tools`."""
        return run_coro_sync(
            lambda: self.adiscover_all_tools(only=only),
            err_if_loop=(
                "MCPRegistry.discover_all_tools() cannot be used with a running event loop; "
                "use await mcp_registry.adiscover_all_tools() instead."
            ),
        )

    # -- internals ----------------------------------------------------------

    def _parse_spec(self, spec: str) -> tuple[str, str]:
        if "__" not in spec:
            raise ValueError(f"Invalid tool spec '{spec}' — use 'source__tool_name'")
        source, tool = spec.split("__", 1)
        if source not in self._sources:
            available = ", ".join(self.source_names) or "(none)"
            raise ValueError(f"Unknown source '{source}' in spec '{spec}'. Available: {available}")
        if not tool.strip():
            raise ValueError(f"Empty tool name in spec '{spec}' — use 'source__tool_name'")
        return source, tool

    def _get_source_semaphore(self, source_name: str, limit: int) -> asyncio.Semaphore:
        stored = self._source_semaphores.get(source_name)
        if stored is not None:
            if stored[0] != limit:
                logger.warning(
                    "Concurrency limit changed for MCP source %r (%d -> %d); keeping existing semaphore",
                    source_name,
                    stored[0],
                    limit,
                )
            return stored[1]
        sem = asyncio.Semaphore(limit)
        self._source_semaphores[source_name] = (limit, sem)
        return sem

    def _resolve(self, name: str, *, missing: list[str] | None = None) -> MCPSourceConfig:
        """Return a resolved config, loading from disk on first access.

        With *missing*, unset ``env_var()`` names are collected there instead of raising, and a config that
        needed placeholders is returned without being cached, so only a full resolve is ever reused to connect.
        """
        entry = self._sources.get(name)
        if entry is None:
            raise ValueError(f"Unknown source '{name}'. Available: {', '.join(self.source_names)}")
        if isinstance(entry, MCPSourceConfig):
            return entry
        from abt.mcps.json_loader import load_mcp_json

        try:
            config = load_mcp_json(entry, missing=missing)
        except EnvVarResolutionError:
            raise
        except Exception:
            logger.exception(
                "Failed to load MCP source %r from %s",
                name,
                entry,
            )
            raise
        if not missing:
            self._sources[name] = config
        return config

    def _resolve_all(self) -> dict[str, MCPSourceConfig]:
        """Resolve every source, logging and skipping failures; unset ``env_var()`` values stay empty.

        Feeds static metadata (docs), which never connects, so a missing credential must not hide a source.
        """
        resolved: dict[str, MCPSourceConfig] = {}
        for name in list(self._sources):
            try:
                resolved[name] = self._resolve(name, missing=[])
            except Exception:
                logger.debug(
                    "Failed to resolve MCP source %r (path-backed); skipping",
                    name,
                    exc_info=True,
                )
        return resolved

    def _ensure_cache(self, ttl_seconds: float) -> TTLCache[tuple[str, str, bool], list[Any]] | None:
        if ttl_seconds <= 0:
            self._cache = None
            self._cache_ttl_seconds = None
            return None
        if self._cache is None or self._cache_ttl_seconds != ttl_seconds:
            self._cache = TTLCache(maxsize=1024, ttl=ttl_seconds, timer=self._cache_timer)
            self._cache_ttl_seconds = ttl_seconds
        return self._cache

    async def _connect_and_load_async(self, source_name: str) -> list[Any] | None:
        """Load tools for one source (delegates to :class:`~abt.mcps.tool_loader.McpToolLoader`)."""
        return await self._tool_loader.connect_and_load_async(source_name)

    @staticmethod
    def _log_retry_before_sleep(state: Any, *, source_name: str, action: str) -> None:
        """Delegate to :mod:`abt.mcps.error_policy` (tests patch/call via registry)."""
        from abt.mcps.error_policy import log_retry_before_sleep

        log_retry_before_sleep(state, source_name=source_name, action=action)


# ---------------------------------------------------------------------------
# Module-level singleton (sources configured lazily)
# ---------------------------------------------------------------------------

mcp_registry = MCPRegistry()


def configure_mcp_sources(
    sources_dir: Path,
    *,
    clear_existing: bool = False,
    registry: MCPRegistry | None = None,
    project_root: Path | None = None,
) -> None:
    """Register MCP source JSON files from a specific directory.

    When *registry* is ``None``, uses :func:`abt.runtime.project_runtime.get_mcp_registry`
    (process singleton unless a :class:`~abt.runtime.project_runtime.ProjectRuntime` is active).
    *project_root* is forwarded to ``abt.mcp_loaders`` entry-point plugins;
    pass it explicitly when known, since ``paths.mcps`` may not be a direct
    child of the project root.
    """
    from abt.mcps.json_loader import discover_and_register
    from abt.runtime.project_runtime import get_mcp_registry

    reg = registry if registry is not None else get_mcp_registry()
    if clear_existing:
        reg.reset()
    discover_and_register(sources_dir, reg, project_root=project_root)
