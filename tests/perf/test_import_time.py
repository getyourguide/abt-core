"""Import-time budget: ``import abt.cli`` must stay fast and must not pull heavy deps.

The *forbidden-modules* check (``abt.cli`` must not transitively pull
LangChain / LangGraph / DeepAgents) is asserted in the default unit suite
at :mod:`tests.unit.test_track_b_invariants`, so every PR gates on it.
"""

from __future__ import annotations

import statistics
import subprocess
import sys
import time

import pytest

# Single-process subprocess budget: measured baseline on an M-series Mac is
# ~120 ms (see ``median(elapsed)`` below). Budget is ~4.2x the observed median,
# which catches regressions without flaking on shared CI runners.
_IMPORT_BUDGET_SECONDS = 0.5


@pytest.mark.perf
def test_import_abt_cli_budget():
    """``import abt.cli`` completes within the single-process budget.

    Uses the median of a small sample so a single cold-cache outlier doesn't
    flip the gate. The subprocess entrypoint guarantees a clean ``sys.modules``.
    """
    samples: list[float] = []
    for _ in range(5):
        start = time.perf_counter()
        result = subprocess.run(
            [sys.executable, "-c", "import abt.cli"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        elapsed = time.perf_counter() - start
        assert result.returncode == 0, f"import abt.cli failed: {result.stderr}"
        samples.append(elapsed)
    median = statistics.median(samples)
    assert median < _IMPORT_BUDGET_SECONDS, (
        f"import abt.cli median={median:.3f}s over {len(samples)} samples, "
        f"budget is {_IMPORT_BUDGET_SECONDS}s (samples={[round(s, 3) for s in samples]})"
    )


@pytest.mark.perf
def test_import_contracts_no_abt_deps():
    """``import abt.contracts`` must not import any other abt.* subpackage."""
    script = (
        "import sys, json; "
        "before = set(sys.modules); "
        "import abt.contracts; "
        "after = set(sys.modules) - before; "
        "abt_mods = [m for m in after if m.startswith('abt.') and not m.startswith('abt.contracts')]; "
        "print(json.dumps(sorted(abt_mods)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"script failed: {result.stderr}"
    import json

    leaked = json.loads(result.stdout.strip())
    assert not leaked, f"abt.contracts imported other abt subpackages: {leaked}"
