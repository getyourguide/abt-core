"""Tests for resolve_agent_tool_result_cache's cacheable_tools resolution."""

from __future__ import annotations

from abt.infra.llm.tool_result_cache import DEFAULT_CACHEABLE_TOOLS
from abt.runtime.agent_build.feature_settings import resolve_agent_tool_result_cache


def test_disabled_by_default_without_yaml():
    assert resolve_agent_tool_result_cache(None) is None


def test_enabled_uses_default_allowlist():
    cache = resolve_agent_tool_result_cache({"enabled": True})
    assert cache is not None
    assert cache._cacheable == DEFAULT_CACHEABLE_TOOLS


def test_cacheable_tools_replaces_defaults():
    cache = resolve_agent_tool_result_cache({"enabled": True, "cacheable_tools": ["search", "get_monitors"]})
    assert cache is not None
    assert cache._cacheable == {"search", "get_monitors"}


def test_cacheable_tools_ignored_when_empty():
    cache = resolve_agent_tool_result_cache({"enabled": True, "cacheable_tools": []})
    assert cache is not None
    assert cache._cacheable == DEFAULT_CACHEABLE_TOOLS
