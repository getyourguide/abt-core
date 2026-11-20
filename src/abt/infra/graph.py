"""Shared topological ordering helpers (DAG layers and stable full orders)."""

from __future__ import annotations

import graphlib
from typing import Literal


def stable_topological_order(
    *,
    nodes: set[str] | frozenset[str],
    predecessors: dict[str, set[str]],
    on_cycle: Literal["error", "sorted"] = "error",
) -> list[str]:
    """Deterministic topological order (``graphlib.TopologicalSorter``, sorted adds).

    *predecessors* maps each node to the set of nodes that must appear before it.
    """
    ts: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
    for n in sorted(nodes):
        ts.add(n, *sorted(predecessors.get(n, set()) & nodes))
    try:
        return list(ts.static_order())
    except graphlib.CycleError:
        if on_cycle == "sorted":
            return sorted(nodes)
        raise ValueError("Circular dependency detected") from None
