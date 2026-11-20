"""Swap tools listed in :data:`abt.contracts.bench.current_stubbed_tools` for stubs.

Used by ``abt bench`` so write tools (post a comment, file a ticket) never execute, and so read
tools can return fixed answers. The stub keeps the tool's name, description and argument schema,
so the model sees the same tool and the call still shows up in ``RunResult.tools_used``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain_core.tools import BaseTool
from pydantic import PrivateAttr

from abt.contracts.bench import STUBBED_TOOL_MESSAGE, current_installed_stubs, current_stubbed_tools
from abt.exceptions import AbtError
from abt.infra._middleware_bridge import resolve_bound_tool_name

_FRAMEWORK_KWARGS = frozenset({"run_manager", "callbacks", "config"})


def stub_response(responses: tuple[tuple[Mapping[str, Any], str], ...], args: Mapping[str, Any]) -> str:
    """The first response whose ``when`` args all equal the call's args (empty ``when`` = always)."""
    for when, returns in responses:
        if all(args.get(key) == value for key, value in when.items()):
            return returns
    return STUBBED_TOOL_MESSAGE


class _StubbedTool(BaseTool):
    name: str
    description: str

    _responses: tuple[tuple[Mapping[str, Any], str], ...] = PrivateAttr(default=())

    def _answer(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
        call = {k: v for k, v in kwargs.items() if k not in _FRAMEWORK_KWARGS}
        if not call and len(args) == 1 and isinstance(args[0], dict):
            call = args[0]
        return stub_response(self._responses, call)

    def _run(self, *args: Any, **kwargs: Any) -> str:
        return self._answer(args, kwargs)

    async def _arun(self, *args: Any, **kwargs: Any) -> str:
        return self._answer(args, kwargs)


def apply_tool_stubs(tools: list[Any]) -> list[Any]:
    """Return *tools* with every tool named in the active stub set replaced by a stub."""
    stubbed = current_stubbed_tools.get()
    if not stubbed:
        return tools
    installed = current_installed_stubs.get()
    bound = frozenset(n for n in (getattr(t, "name", None) for t in tools) if isinstance(n, str))
    # Stub keys may be written like a ``tools:`` entry (``server__getAlerts``) while the tool is bound
    # under the server's own name (``get_alerts``); resolve them the way tool_call_limit keys are.
    key_for: dict[str, str] = {}
    for key in stubbed:
        name = resolve_bound_tool_name(key, bound)
        if name is None:
            continue
        if name in key_for:
            # Two keys for one tool would make the canned response depend on dict order.
            raise AbtError(
                f"stub_tools {key_for[name]!r} and {key!r} both stub tool {name!r}; list it once",
                code="E_BENCH_INVALID",
            )
        key_for[name] = key
    out: list[Any] = []
    for tool in tools:
        name = getattr(tool, "name", None)
        key = key_for.get(name) if isinstance(name, str) else None
        if key is not None and isinstance(tool, BaseTool):
            stub = _StubbedTool(name=tool.name, description=tool.description, args_schema=tool.args_schema)
            stub._responses = tuple(stubbed[key])
            out.append(stub)
            if installed is not None:
                installed.add(key)
        else:
            out.append(tool)
    return out


__all__ = ["apply_tool_stubs", "stub_response"]
