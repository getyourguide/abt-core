"""``abt bench`` — compare a workflow on your checkout against its baseline.

See ``docs/build/benchmarks.md``.
"""

from __future__ import annotations

from typing import Any

__all__ = ["BenchOptions", "run_bench"]


def __getattr__(name: str) -> Any:
    # Lazy: the manifest imports ``abt.bench.models``; that must not pull in the runner.
    if name in __all__:
        from abt.bench import run

        return getattr(run, name)
    raise AttributeError(name)
