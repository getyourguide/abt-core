"""Repairs a tool call naming a tool that doesn't exist, before it costs a round trip.

Tool names are generated token by token like prose, and neither Bedrock Converse nor the
Anthropic API constrains decoding to the bound tool names (grammar-constrained decoding, the
real fix, exists only in runtimes that expose logit masking). So a model can and does emit
``read_file`` for a tool actually named ``file_read``, or reproduce a prompt template's
``$FUNCTION_NAME`` placeholder verbatim. LangGraph's ``ToolNode`` answers with
``INVALID_TOOL_NAME_ERROR_TEMPLATE`` and the model retries — correct, but it costs a full model
call every time.

This middleware runs in ``wrap_tool_call``, which LangGraph deliberately reaches *before*
validating that the tool exists ("Validation is deferred to _execute_tool_async to allow
interceptors to short-circuit requests for unregistered tools" — ``langgraph.prebuilt.tool_node``),
handing over a request with ``tool=None``. When the name maps onto exactly one bound tool, the
call is rewritten and executed; otherwise it falls through to that same error, with one sentence
appended telling the model to retry rather than ask a peer tool why the call failed.

Matching is exact-after-normalization, never fuzzy. ``difflib.get_close_matches`` would happily
route ``file_delete`` to ``file_create``: silently invoking a *different* tool than the model
asked for is far worse than the error this replaces. Every repair logs at WARNING for the same
reason — a rewrite of the model's intent should never be invisible.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import BaseTool

from abt.infra.llm.constants import INVALID_TOOL_NAME_MARKER
from abt.log import get_logger

logger = get_logger(__name__)

#: Appended to ToolNode's bare "try one of [...]" error when this middleware couldn't repair
#: the call (without this, models have spent a whole extra turn asking a peer tool why
#: the call failed instead of just retrying with a name already listed).
_UNREPAIRABLE_EXPLANATION = " Retry with one of those names — do not ask another tool about it."

#: Split a tool name into comparable word tokens: case-folded, punctuation-free. Handles the two
#: observed shapes at once — junk characters (``$FUNCTION_NAME`` -> ``{function, name}``) and
#: word-order swaps (``read_file`` -> ``{read, file}`` == ``file_read``).
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _name_key(name: str) -> frozenset[str]:
    """Return the order-insensitive token key for *name* (empty when it has no word tokens)."""
    return frozenset(t for t in _TOKEN_SPLIT_RE.split(name.lower()) if t)


def build_tool_name_index(tools: list[Any]) -> dict[frozenset[str], BaseTool]:
    """Map each bound tool's token key to that tool, dropping keys claimed by more than one.

    A collision means the key can't identify a single tool (an agent exposing both
    ``repo_search`` and ``search_repo``), so it is dropped rather than resolved arbitrarily —
    an ambiguous repair is exactly the guess this middleware refuses to make.
    """
    by_key: dict[frozenset[str], list[BaseTool]] = {}
    for tool in tools:
        if not isinstance(tool, BaseTool) or not tool.name.strip():
            continue
        if key := _name_key(tool.name):
            by_key.setdefault(key, []).append(tool)
    return {key: found[0] for key, found in by_key.items() if len({t.name for t in found}) == 1}


class ToolNameRepairMiddleware(AgentMiddleware):
    """Rewrites an unresolvable tool call name onto the one bound tool it unambiguously means."""

    def __init__(self, tools: list[Any], *, protected_names: frozenset[str] = frozenset()) -> None:
        super().__init__()
        self._index = build_tool_name_index(tools)
        self._protected_names = protected_names

    @property
    def name(self) -> str:
        return "ToolNameRepairMiddleware"

    def _repaired_request(self, request: Any) -> Any | None:
        """Return a request rewritten onto a real tool, or ``None`` to leave it alone."""
        # ``tool`` is set whenever ToolNode resolved the name itself — nothing to repair.
        if getattr(request, "tool", None) is not None:
            return None
        requested = str(request.tool_call.get("name") or "")
        target = self._index.get(_name_key(requested))
        if target is None:
            # Unknown and unmappable: let ToolNode answer with its invalid-tool error, which
            # lists the real tool names and lets the model correct itself.
            logger.warning("[TOOL_NAME_REPAIR] no unambiguous match for tool name %r — passing through", requested)
            return None
        if target.name in self._protected_names:
            # HumanInTheLoopMiddleware and ToolCallLimitMiddleware act on the name the MODEL
            # emitted, and both have already run by the time a tool call reaches here — so
            # repairing ``read_file`` into a confirmation-gated or call-limited ``file_read``
            # would execute it with no approval prompt and no slot taken.
            # Refuse: the invalid-tool error sends the model back to emit the real name, which
            # the gate or limit then sees on the next round trip.
            logger.warning(
                "[TOOL_NAME_REPAIR] %r maps to protected (confirmation-gated or call-limited) tool %r — "
                "not repairing (the gate and the limit act on the name the model emits)",
                requested,
                target.name,
            )
            return None
        logger.warning("[TOOL_NAME_REPAIR] model called %r; executing bound tool %r", requested, target.name)
        return request.override(
            tool_call={**request.tool_call, "name": target.name},
            tool=target,
        )

    @staticmethod
    def _explained(result: Any) -> Any:
        """Append :data:`_UNREPAIRABLE_EXPLANATION` to an unrepaired invalid-tool-name error.

        Leaves a tool that ran and genuinely failed (same ``status="error"``, different content)
        untouched.
        """
        content = getattr(result, "content", None)
        if getattr(result, "status", "") != "error" or not isinstance(content, str):
            return result
        if INVALID_TOOL_NAME_MARKER not in content:
            return result
        copy = getattr(result, "model_copy", None)
        if copy is None:
            return result
        return copy(update={"content": content + _UNREPAIRABLE_EXPLANATION})

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        return self._explained(handler(self._repaired_request(request) or request))

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        return self._explained(await handler(self._repaired_request(request) or request))
