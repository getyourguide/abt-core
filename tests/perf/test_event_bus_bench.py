"""EventBus hot-path benchmarks.

Run with::

    uv run pytest tests/perf/test_event_bus_bench.py -m perf --benchmark-only

Each benchmark asserts a hard **mean-time budget** so a regression fails CI
loudly instead of drifting silently in benchmark diffs. Budgets are deliberately
generous (≈8–10x the observed M-series Mac baseline) so they survive slower
shared CI runners without being useless. Update the baseline and budget together
if the numbers shift for a legitimate reason (e.g. adding a type filter fast
path).
"""

from __future__ import annotations

import pytest

from abt.contracts.events import CacheHit, CompileFinished, EventBus

# Mean-time budgets in seconds. Baselines on an M-series Mac are in the
# ~120–520 ns range (see test_event_bus_bench baseline in tests/perf); budgets
# are ≈8–10x that to absorb CI jitter without masking a real regression.
_BUDGET_EMIT_EMPTY_S = 1.0e-6  # 1000 ns vs. ~125 ns baseline
_BUDGET_EMIT_TYPE_FILTERED_S = 1.0e-6  # 1000 ns vs. ~160 ns baseline
_BUDGET_EMIT_5_SUBS_S = 5.0e-6  # 5000 ns vs. ~520 ns baseline


@pytest.mark.perf
def test_emit_no_subscribers(benchmark):
    """``emit()`` with zero subscribers — pure overhead measurement."""
    bus = EventBus()
    event = CompileFinished(n_agents=1, elapsed_seconds=1.0)
    benchmark(bus.emit, event)
    mean = benchmark.stats.stats.mean
    assert mean < _BUDGET_EMIT_EMPTY_S, (
        f"emit(no-subs) mean={mean * 1e9:.1f}ns over budget {_BUDGET_EMIT_EMPTY_S * 1e9:.0f}ns"
    )


@pytest.mark.perf
def test_emit_with_subscribers(benchmark):
    """``emit()`` with 5 subscribers — measures dispatch overhead."""
    bus = EventBus()
    counter = [0]
    for _ in range(5):
        bus.subscribe(lambda e: counter.__setitem__(0, counter[0] + 1))

    event = CompileFinished(n_agents=1, elapsed_seconds=1.0)
    benchmark(bus.emit, event)
    mean = benchmark.stats.stats.mean
    assert mean < _BUDGET_EMIT_5_SUBS_S, (
        f"emit(5-subs) mean={mean * 1e9:.1f}ns over budget {_BUDGET_EMIT_5_SUBS_S * 1e9:.0f}ns"
    )


@pytest.mark.perf
def test_emit_type_filtered(benchmark):
    """``subscribe_type()`` dispatch — only matching subscribers fire."""
    bus = EventBus()
    hits = [0]
    bus.subscribe_type(CacheHit, lambda e: hits.__setitem__(0, hits[0] + 1))
    event = CompileFinished()
    benchmark(bus.emit, event)
    assert hits[0] == 0, "Type-filtered subscriber should not fire for non-matching event"
    mean = benchmark.stats.stats.mean
    assert mean < _BUDGET_EMIT_TYPE_FILTERED_S, (
        f"emit(type-filtered miss) mean={mean * 1e9:.1f}ns over budget {_BUDGET_EMIT_TYPE_FILTERED_S * 1e9:.0f}ns"
    )
