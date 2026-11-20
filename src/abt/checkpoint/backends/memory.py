"""Memory checkpoint backend — always available, ephemeral (in-process only)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver


class MemoryBackend:
    """Default backend: wraps ``MemorySaver`` in a trivial async context manager.

    State is lost when the process exits.  Suitable for interactive ``abt run``
    sessions and CI where cross-run persistence is not needed.
    """

    @asynccontextmanager
    async def build(self, *, spec_config: dict[str, Any], workspace_dir: Path | None):
        yield MemorySaver()

    def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
        return {}


#: Singleton registered in the checkpoint registry.
memory_backend = MemoryBackend()

__all__ = ["MemoryBackend", "memory_backend"]
