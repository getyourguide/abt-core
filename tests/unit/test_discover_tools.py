"""Regression tests for discover_tools() — ensures LangChain @tool instances are found."""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.tools import BaseTool

from abt.runtime.base import discover_tools
from abt.runtime.tool_registry import declared_tool_names

_TOOL_MODULE = '''\
from langchain_core.tools import tool

@tool
def greet_user(name: str) -> str:
    """Say hello to a user."""
    return f"Hello, {name}!"

@tool
def add_numbers(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b
'''

_PLAIN_FUNCTION_MODULE = '''\
def not_a_tool(x: str) -> str:
    """Regular function, not decorated with @tool."""
    return x.upper()

class SomeClass:
    name = "sneaky"
'''

_MIXED_MODULE = '''\
from langchain_core.tools import tool

@tool
def real_tool(x: str) -> str:
    """A real tool."""
    return x

def plain_function(x: str) -> str:
    """Not a tool."""
    return x
'''


_BROKEN_TOOL_MODULE = '''\
import module_that_does_not_exist
from langchain_core.tools import StructuredTool, tool

@tool
def broken_tool(text: str) -> str:
    """Never loads."""
    return text

renamed = StructuredTool.from_function(func=lambda x: x, name="renamed_tool", description="d")
'''


def test_discover_tools_finds_langchain_tools(tmp_path: Path) -> None:
    (tmp_path / "greetings.py").write_text(_TOOL_MODULE)
    result = discover_tools(tmp_path)
    assert "greet_user" in result
    assert "add_numbers" in result
    assert isinstance(result["greet_user"], BaseTool)
    assert isinstance(result["add_numbers"], BaseTool)


def test_discover_tools_skips_underscore_files(tmp_path: Path) -> None:
    (tmp_path / "_private.py").write_text(_TOOL_MODULE)
    result = discover_tools(tmp_path)
    assert result == {}


def test_discover_tools_skips_non_tool_callables(tmp_path: Path) -> None:
    (tmp_path / "helpers.py").write_text(_PLAIN_FUNCTION_MODULE)
    result = discover_tools(tmp_path)
    assert result == {}


def test_discover_tools_only_returns_tools_from_mixed_module(tmp_path: Path) -> None:
    (tmp_path / "mixed.py").write_text(_MIXED_MODULE)
    result = discover_tools(tmp_path)
    assert "real_tool" in result
    assert "plain_function" not in result
    assert len(result) == 1


def test_discover_tools_empty_dir(tmp_path: Path) -> None:
    result = discover_tools(tmp_path)
    assert result == {}


def test_discover_tools_nonexistent_dir(tmp_path: Path) -> None:
    result = discover_tools(tmp_path / "does_not_exist")
    assert result == {}


def test_discover_tools_skips_module_that_fails_to_import(tmp_path: Path) -> None:
    (tmp_path / "good.py").write_text(_TOOL_MODULE)
    (tmp_path / "broken.py").write_text(_BROKEN_TOOL_MODULE)
    result = discover_tools(tmp_path)
    assert "greet_user" in result
    assert len(result.load_errors) == 1
    failure = result.load_errors[0]
    assert "broken.py" in failure.message
    assert "module_that_does_not_exist" in failure.message
    assert failure.tool_names == {"broken_tool", "renamed_tool"}


def test_discover_tools_records_unparsable_module_without_tool_names(tmp_path: Path) -> None:
    (tmp_path / "typo.py").write_text("def broken(:\n")
    result = discover_tools(tmp_path)
    assert len(result.load_errors) == 1
    assert result.load_errors[0].tool_names == frozenset()


def test_discover_tools_skips_package_that_fails_to_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    packages = tmp_path / ".abt_packages"
    healthy = packages / "healthy-pkg" / "tools"
    healthy.mkdir(parents=True)
    (healthy / "leaf.py").write_text(_TOOL_MODULE)
    (healthy / "__init__.py").write_text("from .leaf import greet_user\n")
    broken = packages / "broken-pkg" / "tools"
    broken.mkdir(parents=True)
    (broken / "leaf.py").write_text(_BROKEN_TOOL_MODULE)
    (broken / "__init__.py").write_text("from .leaf import broken_tool\n")
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
    result = discover_tools(tmp_path / "no_project_tools")
    assert "greet_user" in result
    assert "broken_tool" not in result
    assert len(result.load_errors) == 1
    assert result.load_errors[0].tool_names == {"broken_tool", "renamed_tool"}


def test_discover_tools_loads_package_init_with_relative_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_root = tmp_path / ".abt_packages" / "demo-pkg"
    tools_dir = pkg_root / "tools"
    tools_dir.mkdir(parents=True)
    (tools_dir / "_core.py").write_text("VALUE = 'ok'\n")
    (tools_dir / "leaf.py").write_text(
        "from langchain_core.tools import tool\n"
        "from ._core import VALUE\n"
        "@tool\n"
        "def demo_tool(x: str) -> str:\n"
        '    """Demo tool."""\n'
        "    return VALUE + x\n"
    )
    (tools_dir / "__init__.py").write_text("from .leaf import demo_tool\n")
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
    result = discover_tools()
    assert "demo_tool" in result


def test_declared_tool_names_reads_decorators_keywords_and_class_attributes(tmp_path: Path) -> None:
    src = tmp_path / "m.py"
    src.write_text(
        "from langchain_core.tools import BaseTool, StructuredTool, tool\n"
        "@tool\n"
        "def plain(x): ...\n"
        '@tool("explicit")\n'
        "def decorated(x): ...\n"
        'built = StructuredTool.from_function(func=len, name="from_kw", description="d")\n'
        "class Mine(BaseTool):\n"
        '    name: str = "class_attr"\n'
        '    description: str = "d"\n'
        "def not_a_tool(x): ...\n"
    )
    assert declared_tool_names([src]) == {"plain", "decorated", "explicit", "from_kw", "class_attr"}


def test_declared_tool_names_is_unknown_when_any_source_is_unparsable(tmp_path: Path) -> None:
    good = tmp_path / "good.py"
    good.write_text("from langchain_core.tools import tool\n@tool\ndef known(x): ...\n")
    bad = tmp_path / "bad.py"
    bad.write_text("def broken(:\n")
    assert declared_tool_names([good, bad]) == frozenset()
