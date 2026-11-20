"""Core orchestration APIs.

Attributes are resolved lazily via :pep:`562` so importing from a subpackage
(for example ``abt.core.handlers.models``) does not eagerly pull in the heavy
orchestrator module graph.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from abt.contracts.types import RunResult
    from abt.core.orchestrator import run_agent

__all__ = ["RunResult", "run_agent"]


def __getattr__(name: str):
    if name == "run_agent":
        from abt.core.orchestrator import run_agent

        return run_agent
    if name == "RunResult":
        from abt.contracts.types import RunResult

        return RunResult
    raise AttributeError(f"module 'abt.core' has no attribute {name!r}")
