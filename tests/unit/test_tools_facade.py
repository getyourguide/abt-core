"""``from abt import tool`` is LangChain's tool decorator, so abt's discovery finds what a module declares."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import langchain.tools
import langchain_core.tools
from pydantic import BaseModel

import abt
from abt.runtime.tool_registry import ToolRegistry, declared_tool_names


def test_top_level_tool_names_are_the_langchain_objects() -> None:
    assert abt.tool is langchain_core.tools.tool
    assert abt.BaseTool is langchain_core.tools.BaseTool
    assert abt.StructuredTool is langchain_core.tools.StructuredTool
    assert abt.ToolException is langchain_core.tools.ToolException
    assert abt.InjectedToolArg is langchain_core.tools.InjectedToolArg
    assert abt.InjectedToolCallId is langchain_core.tools.InjectedToolCallId
    assert abt.ToolRuntime is langchain.tools.ToolRuntime


def test_tool_declared_with_the_top_level_name_is_discovered(tmp_path: Path) -> None:
    path = tmp_path / "weather.py"
    path.write_text(
        'from abt import tool\n\n\n@tool\ndef get_weather(city: str) -> str:\n    """Weather."""\n    return city\n'
    )
    assert declared_tool_names([path]) == frozenset({"get_weather"})

    spec = importlib.util.spec_from_file_location("weather_tools", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    registry = ToolRegistry()
    registry.add_module_tools(module, origin="project", file="weather.py")
    assert registry.sources == {"get_weather": ("project", "weather.py")}


def test_isolated_tool_takes_the_same_options_as_tool() -> None:
    class Args(BaseModel):
        n: int

    def count(n: int) -> str:
        """Count."""
        return str(n)

    options = {"description": "Count it.", "return_direct": True, "args_schema": Args}
    plain = abt.tool("counter", **options)(count)
    isolated = abt.isolated_tool("counter", requires=["humanize>=4"], **options)(count)
    assert (isolated.name, isolated.description, isolated.return_direct, isolated.args_schema) == (
        plain.name,
        plain.description,
        plain.return_direct,
        plain.args_schema,
    )


def test_isolated_tool_declarations_are_discovered_statically(tmp_path: Path) -> None:
    path = tmp_path / "isolated_weather.py"
    path.write_text(
        "from abt import isolated_tool\n\n"
        '@isolated_tool("named", requires=["humanize>=4"])\ndef first(x: int) -> int:\n    """t"""\n    return x\n\n'
        '@isolated_tool(requires=["humanize>=4"])\ndef second(x: int) -> int:\n    """t"""\n    return x\n'
    )
    assert {"named", "second"} <= declared_tool_names([path])
