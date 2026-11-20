"""``@isolated_tool``: a tool that runs in its own Python environment.

The tool worker loads this file by path into an environment where abt is not installed, so module level may use
only the standard library. ``langchain_core`` is imported inside the decorator, which runs in that environment too
(it is installed there): the decorator makes the tool, the runtime (``abt.runtime.tool_registry``) wraps the call.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

__all__ = ["ISOLATION_METADATA_KEY", "isolated_tool"]

#: ``tool.metadata`` key holding the declaration; read at compile time into ``ToolResource.isolation``.
ISOLATION_METADATA_KEY = "abt_isolation"

# Set by the worker from the request, so ``isolated_tool.credentials()`` works where abt is not installed.
_credentials: dict[str, dict[str, str]] = {}


def _str_list(name: str, value: Iterable[str]) -> list[str]:
    if isinstance(value, str):
        raise TypeError(f"@isolated_tool {name}= must be a list of strings, got {value!r}")
    items = list(value)  # materialized first: a generator would be exhausted by the check
    if not all(isinstance(v, str) for v in items):
        raise TypeError(f"@isolated_tool {name}= must be a list of strings, got {items!r}")
    return items


class _IsolatedTool:
    """``isolated_tool(...)`` makes a tool; ``isolated_tool.credentials(ns)`` reads a declared credentials block."""

    def __call__(
        self,
        name_or_callable: str | None = None,
        *,
        requires: Iterable[str],
        python: str | None = None,
        env: Iterable[str] = (),
        credentials: Iterable[str] = (),
        **tool_options: Any,
    ) -> Callable[[Any], Any]:
        """Make a tool that runs in a virtualenv holding *requires*.

        Takes the same options as LangChain's ``tool`` (``name_or_callable``, ``description``, ``args_schema``, ...),
        which it passes through unchanged. *env* names host environment variables the tool may read and
        *credentials* names the ``credentials.<namespace>`` blocks it may read through
        ``isolated_tool.credentials(namespace)``; nothing else of the host environment reaches it.
        """
        from langchain_core.tools import BaseTool, tool

        if python is not None and not isinstance(python, str):
            raise TypeError(f"@isolated_tool python= must be a string like '3.12', got {python!r}")
        if callable(name_or_callable):
            raise TypeError("@isolated_tool takes its options in parentheses: write @isolated_tool(requires=[...])")
        if "runnable" in tool_options:
            raise TypeError("@isolated_tool decorates a function; runnable= is not supported")
        declaration = {
            "requires": _str_list("requires", requires),
            "python": python,
            "env": _str_list("env", env),
            "credentials": _str_list("credentials", credentials),
        }
        make_tool = tool(name_or_callable, **tool_options)

        def decorate(function: Any) -> Any:
            if isinstance(function, BaseTool):
                raise TypeError("@isolated_tool makes the tool itself: remove the @tool decorator")
            made = make_tool(function)
            made.metadata = {**(made.metadata or {}), ISOLATION_METADATA_KEY: declaration}
            return made

        return decorate

    @staticmethod
    def credentials(namespace: str) -> dict[str, str]:
        try:
            return dict(_credentials[namespace])
        except KeyError:
            raise KeyError(
                f"credentials namespace {namespace!r} is not available: list it in @isolated_tool(credentials=[...])"
            ) from None


isolated_tool = _IsolatedTool()
