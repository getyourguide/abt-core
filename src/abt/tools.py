"""The tool API behind ``from abt import tool``: LangChain's tool objects under abt's names.

Authors write ``from abt import tool`` and ``@tool`` and never import LangChain. These are the same objects
LangChain exposes, so discovery and execution are unchanged. ``abt/__init__.py`` re-exports these names lazily.

``ToolRuntime`` is resolved on first access: it lives in ``langchain.tools``, which the isolated-tool worker does
not install (it has only ``langchain_core``), and that worker loads this module too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain_core.tools import (
    BaseTool,
    InjectedToolArg,
    InjectedToolCallId,
    StructuredTool,
    ToolException,
    tool,
)

if TYPE_CHECKING:
    from langchain.tools import ToolRuntime

__all__ = [
    "BaseTool",
    "InjectedToolArg",
    "InjectedToolCallId",
    "StructuredTool",
    "ToolException",
    "ToolRuntime",
    "tool",
]


def __getattr__(name: str) -> Any:
    if name == "ToolRuntime":
        from langchain.tools import ToolRuntime

        return ToolRuntime
    raise AttributeError(f"module 'abt.tools' has no attribute {name!r}")
