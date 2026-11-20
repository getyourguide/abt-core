"""Tests for per-run tool result cache."""

from __future__ import annotations

from abt.infra.llm.tool_result_cache import ToolResultCache


def test_cache_key_returns_none_for_non_cacheable_tool() -> None:
    cache = ToolResultCache()
    assert cache.key("task", {"description": "hi"}) is None


def test_cache_key_returns_hash_for_cacheable_tool() -> None:
    cache = ToolResultCache()
    key = cache.key("read_file", {"file_path": "/foo/bar.py"})
    assert key is not None
    assert key.startswith("read_file:")


def test_cache_key_stable_for_same_args() -> None:
    cache = ToolResultCache()
    k1 = cache.key("grep", {"pattern": "foo", "path": "/src"})
    k2 = cache.key("grep", {"path": "/src", "pattern": "foo"})
    assert k1 == k2


def test_get_miss_then_hit() -> None:
    cache = ToolResultCache()
    key = cache.key("read_file", {"file_path": "/x"})
    assert cache.get(key) is None
    assert cache.misses == 1
    assert cache.hits == 0

    cache.put(key, "file contents")
    assert cache.get(key) == "file contents"
    assert cache.hits == 1


def test_put_skips_oversized_results() -> None:
    cache = ToolResultCache()
    key = cache.key("read_file", {"file_path": "/big"})
    cache.put(key, "x" * 60_000)
    assert cache.get(key) is None


def test_put_respects_max_entries() -> None:
    cache = ToolResultCache(max_entries=2)
    cache.put("k1", "v1")
    cache.put("k2", "v2")
    cache.put("k3", "v3")
    assert cache.get("k1") == "v1"
    assert cache.get("k2") == "v2"
    assert cache.get("k3") is None


def test_invalidate_on_mutation_clears_cache() -> None:
    cache = ToolResultCache()
    key = cache.key("read_file", {"file_path": "/x"})
    cache.put(key, "old content")
    assert cache.get(key) == "old content"

    cache.invalidate_on_mutation("write_file")
    assert cache.get(key) is None
    assert cache.invalidations == 1


def test_invalidate_on_non_mutating_tool_noop() -> None:
    cache = ToolResultCache()
    key = cache.key("read_file", {"file_path": "/x"})
    cache.put(key, "content")

    cache.invalidate_on_mutation("read_file")
    assert cache.get(key) == "content"
    assert cache.invalidations == 0


def test_the_renamed_repo_search_tool_is_cacheable() -> None:
    from abt.infra.llm.tool_result_cache import DEFAULT_CACHEABLE_TOOLS

    assert "git_repo_search" in DEFAULT_CACHEABLE_TOOLS
