"""Tests for injectable :class:`ProjectRuntime` (MCP registry / config factories scope)."""

from __future__ import annotations

from abt.mcps.registry import MCPRegistry
from abt.mcps.registry import mcp_registry as process_mcp_registry
from abt.runtime.project_runtime import (
    ProjectRuntime,
    get_mcp_registry,
    project_runtime_var,
)


def test_get_mcp_registry_default_is_process_singleton() -> None:
    token = project_runtime_var.set(None)
    try:
        assert get_mcp_registry() is process_mcp_registry
    finally:
        project_runtime_var.reset(token)


def test_get_mcp_registry_uses_active_project_runtime() -> None:
    custom = MCPRegistry()
    rt = ProjectRuntime(mcp_registry=custom)
    token = project_runtime_var.set(rt)
    try:
        assert get_mcp_registry() is custom
        assert get_mcp_registry() is not process_mcp_registry
    finally:
        project_runtime_var.reset(token)
