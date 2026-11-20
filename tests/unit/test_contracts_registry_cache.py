from __future__ import annotations

from abt.contracts.registry import _PROJECT_LAYER_CACHE_MAXSIZE, _project_layer_cache


def test_project_layer_cache_is_bounded_lru() -> None:
    """Regression test: a full cache evicts only the least-recently-used entry
    (see ``PluginRegistry._project_layer``).
    """
    _project_layer_cache.clear()
    for i in range(_PROJECT_LAYER_CACHE_MAXSIZE):
        _project_layer_cache[("group", "mark", f"dir-{i}", f"fp-{i}")] = {"n": i}

    # Touch the oldest entry so it's no longer the least-recently-used one.
    oldest_key = ("group", "mark", "dir-0", "fp-0")
    _project_layer_cache[oldest_key]

    # Inserting one more entry should evict exactly the LRU entry (dir-1), not
    # wipe the whole cache.
    _project_layer_cache[("group", "mark", "dir-new", "fp-new")] = {"n": "new"}

    assert len(_project_layer_cache) == _PROJECT_LAYER_CACHE_MAXSIZE
    assert oldest_key in _project_layer_cache
    assert ("group", "mark", "dir-1", "fp-1") not in _project_layer_cache
    assert ("group", "mark", "dir-new", "fp-new") in _project_layer_cache
