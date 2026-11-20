"""Runtime concurrency budget — single choke point for parallelism across subsystems.

abt-core exposes one user-facing knob (``--threads N`` on the CLI, or ``ABT_THREADS``
in the environment) that caps parallelism across otherwise-independent subsystems:

- MCP tool discovery (``mcp_source_max_concurrency`` upper-bound)
- Workflow frontier batches (``ABT_SEQUENTIAL_MAX_CONCURRENCY`` fallback)
- Doctor deep-review LLM fan-out (``config.doctor.deep_max_concurrency`` upper-bound)
- Future hook execution (C11) / retriever parallelism

Subsystems keep their own finer-grained knobs; the budget is an *upper bound* layered on top.
Unset = library default of :data:`DEFAULT_THREADS` (4).

Design notes:

- All positive-int env vars in this module are parsed through :func:`_parse_positive_int`
  so logging and error semantics stay consistent.
- :func:`resolve_env_budget` is the choke point subsystems call: it honors their own env var
  when set and falls back to the shared budget otherwise.
- :class:`ConcurrencyBudget` exposes the resolved value + its source for diagnostics (doctor,
  debug logs, future ``abt config show``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from abt.log import get_logger

logger = get_logger(__name__)

ABT_THREADS_ENV = "ABT_THREADS"
DEFAULT_THREADS = 4

BudgetSource = Literal["env", "default"]


@dataclass(frozen=True, slots=True)
class ConcurrencyBudget:
    """Resolved concurrency budget plus the source that produced it (for diagnostics)."""

    value: int
    source: BudgetSource

    def __post_init__(self) -> None:
        if self.value < 1:
            raise ValueError(f"ConcurrencyBudget.value must be >= 1 (got {self.value})")


def _parse_positive_int(name: str, raw: str | None) -> int | None:
    """Parse a positive int from ``raw`` (typically an env-var value).

    Returns ``None`` for unset/blank/invalid/non-positive inputs. Malformed values are logged
    at ``WARNING`` so misconfigurations are visible without crashing the process.
    """
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        n = int(stripped)
    except ValueError:
        logger.warning("Invalid %s=%r; expected a positive integer — ignoring", name, raw)
        return None
    if n < 1:
        logger.warning("%s must be >= 1 (got %d) — ignoring", name, n)
        return None
    return n


def resolve_concurrency_budget() -> ConcurrencyBudget:
    """Resolve the effective concurrency budget with its source.

    Resolution order: ``ABT_THREADS`` env var → :data:`DEFAULT_THREADS`.
    """
    parsed = _parse_positive_int(ABT_THREADS_ENV, os.environ.get(ABT_THREADS_ENV))
    if parsed is not None:
        return ConcurrencyBudget(value=parsed, source="env")
    return ConcurrencyBudget(value=DEFAULT_THREADS, source="default")


def get_threads_budget() -> int:
    """Return the effective concurrency budget (>= 1).

    Thin wrapper over :func:`resolve_concurrency_budget` for call sites that only need the int.
    """
    return resolve_concurrency_budget().value


def set_threads_budget(value: int | None) -> None:
    """Publish the budget via ``ABT_THREADS`` so subprocesses and descendant code see it.

    ``None`` removes the override (subsequent :func:`get_threads_budget` returns the default).
    Values < 1 raise :class:`ValueError`.
    """
    if value is None:
        os.environ.pop(ABT_THREADS_ENV, None)
        return
    if value < 1:
        raise ValueError(f"threads budget must be >= 1 (got {value})")
    os.environ[ABT_THREADS_ENV] = str(int(value))


@contextmanager
def threads_budget_override(value: int | None) -> Iterator[int]:
    """Temporarily pin the budget (tests and SDK callers that need a scoped override).

    Yields the effective budget that will be seen by :func:`get_threads_budget` for the block.
    Restores the previous ``ABT_THREADS`` value (or absence) on exit, even if the caller
    mutates the env var inside the block.
    """
    prev = os.environ.get(ABT_THREADS_ENV)
    try:
        set_threads_budget(value)
        yield get_threads_budget()
    finally:
        if prev is None:
            os.environ.pop(ABT_THREADS_ENV, None)
        else:
            os.environ[ABT_THREADS_ENV] = prev


def cap_by_threads_budget(limit: int, *, minimum: int = 1) -> int:
    """Clamp ``limit`` to ``[minimum, threads_budget]``.

    Convenience for subsystems that already compute their own limit and want to cap it by the
    global budget (e.g. ``mcp_source_max_concurrency``, ``doctor_deep_max_concurrency``).
    ``limit`` < ``minimum`` (including 0 / negative misconfigurations) clamps to ``minimum``.
    """
    return max(minimum, min(limit, get_threads_budget()))


def resolve_env_budget(env_var: str) -> int:
    """Resolve a subsystem's concurrency setting, **always** bounded by the global budget.

    Precedence (highest first):

    1. ``env_var`` (positive integer) — the subsystem's fine-grained knob, then clamped by
       :func:`get_threads_budget` so the global cap is never exceeded.
    2. Global :func:`get_threads_budget` (``ABT_THREADS`` or :data:`DEFAULT_THREADS`).

    Invalid / non-positive ``env_var`` values are logged and fall through to step 2, so a
    typo does not silently disable a subsystem's parallelism.
    """
    budget = get_threads_budget()
    parsed = _parse_positive_int(env_var, os.environ.get(env_var))
    if parsed is not None:
        return min(parsed, budget)
    return budget


__all__ = [
    "ABT_THREADS_ENV",
    "DEFAULT_THREADS",
    "ConcurrencyBudget",
    "cap_by_threads_budget",
    "get_threads_budget",
    "resolve_concurrency_budget",
    "resolve_env_budget",
    "set_threads_budget",
    "threads_budget_override",
]
