"""Singular test registry and dispatch helpers."""

from __future__ import annotations

from functools import cache
from typing import Any

from abt.contracts.registry import discover_entrypoint_plugins

ENTRYPOINT_GROUP = "abt.singular_tests"


def _accept_runner(obj: Any) -> bool:
    return (
        hasattr(obj, "top_level_key") and callable(getattr(obj, "parse", None)) and callable(getattr(obj, "run", None))
    )


@cache
def load_singular_test_runners() -> dict[str, Any]:
    """Return ``top_level_key -> runner`` from ``abt.singular_tests`` entry points."""
    out: dict[str, Any] = {}
    for _name, obj in discover_entrypoint_plugins(ENTRYPOINT_GROUP, accept=_accept_runner).items():
        runner = obj() if isinstance(obj, type) else obj
        key = str(getattr(runner, "top_level_key", "")).strip()
        if key:
            out[key] = runner
    return out


__all__ = ["load_singular_test_runners"]
