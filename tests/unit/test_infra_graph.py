"""Unit tests for :mod:`abt.infra.graph`."""

from __future__ import annotations

import pytest

from abt.infra.graph import stable_topological_order


def test_stable_topological_order_happy_path() -> None:
    nodes = {"x", "y", "z"}
    pred = {"x": set(), "y": {"x"}, "z": {"x"}}
    order = stable_topological_order(nodes=nodes, predecessors=pred)
    assert order.index("x") < order.index("y")
    assert order.index("x") < order.index("z")


def test_stable_topological_order_cycle_error() -> None:
    nodes = frozenset({"a", "b"})
    pred = {"a": {"b"}, "b": {"a"}}
    with pytest.raises(ValueError, match="Circular dependency"):
        stable_topological_order(nodes=nodes, predecessors=pred, on_cycle="error")


def test_stable_topological_order_cycle_sorted_fallback() -> None:
    nodes = frozenset({"b", "a"})
    pred = {"a": {"b"}, "b": {"a"}}
    order = stable_topological_order(nodes=nodes, predecessors=pred, on_cycle="sorted")
    assert order == ["a", "b"]
