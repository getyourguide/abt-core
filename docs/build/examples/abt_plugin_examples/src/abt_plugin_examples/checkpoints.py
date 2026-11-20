"""``abt.checkpoint_backends`` example: the zero-boilerplate ``wrap_checkpointer`` path.

Wraps an already-built async-context-manager checkpointer factory instead of
hand-writing a backend class. This demo wraps ``MemorySaver`` (in-process only,
same lifetime as the built-in ``memory`` backend) purely to show the
``wrap_checkpointer`` mechanism end to end; a real backend would wrap
``AsyncPostgresSaver.from_conn_string(...)`` or similar (see
``docs/project/extending.md`` for that variant).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from abt.checkpoint import wrap_checkpointer


@asynccontextmanager
async def _open_memory_saver(spec_config: dict[str, Any]):
    yield MemorySaver()


demo_memory_backend = wrap_checkpointer("demo_memory", _open_memory_saver)

__all__ = ["demo_memory_backend"]
