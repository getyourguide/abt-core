"""Per-run tool result cache — prevents duplicate tool calls from bloating context.

Read-only tools (read_file, grep, ls, etc.) return identical results for identical
arguments within a single run.  This module caches those results and short-circuits
repeat calls, returning a ``[CACHED]`` marker that signals the agent (and loop
detection) that it is repeating itself.

Installed as :class:`ToolResultCacheMiddleware` (a ``wrap_tool_call`` middleware) by
:func:`abt.runtime.middleware_builder.build_agent_middleware`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from abt.infra.llm.loop_detection.message_parsing import hash_args
from abt.log import get_logger

logger = get_logger(__name__)

DEFAULT_CACHEABLE_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "grep",
        "glob",
        "ls",
        "list_dir",
        "git_repo_search",
        "search_code",
    }
)

DEFAULT_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "create_file",
        "delete_file",
        "move_file",
        "rename_file",
        "bash",
        "shell",
        "run_command",
    }
)

_MAX_CACHED_RESULT_CHARS = 50_000

#: Prefix on a cache-hit result's content. Shared with :mod:`abt.infra.llm.tool_call_limit`,
#: which uses it to avoid counting free cache hits against a tool's per-run call limit.
CACHE_HIT_MARKER = "[CACHED — identical call returned earlier this session]"


class ToolResultCache:
    """In-memory per-run cache keyed on (tool_name, hash(args)).

    Automatically invalidates all entries when a mutating tool (write, edit,
    bash, etc.) is invoked, preventing stale reads after workspace changes.
    """

    def __init__(
        self,
        cacheable_tools: frozenset[str] = DEFAULT_CACHEABLE_TOOLS,
        mutating_tools: frozenset[str] = DEFAULT_MUTATING_TOOLS,
        max_entries: int = 256,
    ) -> None:
        self._store: dict[str, str] = {}
        self._cacheable = cacheable_tools
        self._mutating = mutating_tools
        self._max_entries = max_entries
        self.hits = 0
        self.misses = 0
        self.invalidations = 0

    def key(self, tool_name: str, args: Any) -> str | None:
        if tool_name not in self._cacheable:
            return None
        return f"{tool_name}:{hash_args(args)}"

    def get(self, cache_key: str) -> str | None:
        result = self._store.get(cache_key)
        if result is not None:
            self.hits += 1
        else:
            self.misses += 1
        return result

    def put(self, cache_key: str, result: str) -> None:
        if len(result) > _MAX_CACHED_RESULT_CHARS:
            return
        if len(self._store) < self._max_entries:
            self._store[cache_key] = result

    def invalidate_on_mutation(self, tool_name: str) -> None:
        """Clear all cached results if a mutating tool was invoked."""
        if tool_name in self._mutating and self._store:
            self.invalidations += 1
            self._store.clear()


class ToolResultCacheMiddleware(AgentMiddleware):
    """Serve repeat read-only tool calls from :class:`ToolResultCache`; invalidate on mutation.

    A ``wrap_tool_call`` middleware: the cache key uses the tool call's (already name-repaired)
    name and args, a hit short-circuits with a ``[CACHED]`` ``ToolMessage`` carrying the
    original ``tool_call_id``, and only successful string results are stored.
    """

    def __init__(self, cache: ToolResultCache) -> None:
        super().__init__()
        self._cache = cache

    @property
    def name(self) -> str:
        return "ToolResultCacheMiddleware"

    def _lookup(self, request: Any) -> tuple[str | None, ToolMessage | None]:
        call = request.tool_call
        tool_name = str(call.get("name") or "")
        self._cache.invalidate_on_mutation(tool_name)
        cache_key = self._cache.key(tool_name, call.get("args") or {})
        if cache_key is None:
            return None, None
        cached = self._cache.get(cache_key)
        if cached is None:
            return cache_key, None
        hit = ToolMessage(content=f"{CACHE_HIT_MARKER}\n{cached}", name=tool_name, tool_call_id=call.get("id") or "")
        return cache_key, hit

    def _store(self, cache_key: str | None, result: Any) -> Any:
        if (
            cache_key is not None
            and isinstance(result, ToolMessage)
            and result.status != "error"
            and isinstance(result.content, str)
        ):
            self._cache.put(cache_key, result.content)
        return result

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        cache_key, hit = self._lookup(request)
        if hit is not None:
            return hit
        return self._store(cache_key, handler(request))

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        cache_key, hit = self._lookup(request)
        if hit is not None:
            return hit
        return self._store(cache_key, await handler(request))
