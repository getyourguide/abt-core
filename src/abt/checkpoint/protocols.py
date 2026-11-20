"""CheckpointerProvider protocol (no abt.* runtime imports)."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class CheckpointerProvider(Protocol):
    """Contract for pluggable checkpoint backends.

    Each backend exposes:
    - ``build()``      — async context manager that yields a ``BaseCheckpointSaver``.
    - ``extra_configurable()`` — extra keys merged into LangGraph's ``configurable``
      dict (e.g. ``actor_id`` for Bedrock AgentCore).
    """

    def build(
        self,
        *,
        spec_config: dict[str, Any],
        workspace_dir: Path | None,
    ) -> AbstractAsyncContextManager:
        """Return an async context manager that yields a ``BaseCheckpointSaver``.

        The manager must guarantee cleanup even when the body raises.
        """
        ...

    def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
        """Keys merged into LangGraph's ``configurable`` dict for every graph run.

        Return an empty dict for backends that do not need extra configurable keys
        (memory, sqlite). Bedrock AgentCore uses ``{"actor_id": ...}``.
        """
        return {}


__all__ = ["CheckpointerProvider"]
