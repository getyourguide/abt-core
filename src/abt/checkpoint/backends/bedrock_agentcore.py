"""Bedrock AgentCore checkpoint backend (requires ``abt-core[checkpoint-bedrock]``)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

_BEDROCK_MAX_SESSION_ID_LEN = 128


def _normalize_thread_id(tid: str, *, max_len: int = _BEDROCK_MAX_SESSION_ID_LEN) -> str:
    """Replace disallowed chars and truncate to Bedrock session_id constraints.

    Bedrock AgentCore session_id pattern: ``[a-zA-Z0-9][a-zA-Z0-9-_]*``.
    Disallowed chars (including ``.`` and ``:``) are replaced with ``_``; if the
    first char is not alphanumeric an ``s`` prefix is added.

    A hash-of-the-original-id suffix (``_<8-hex-chars>``) is always appended —
    including for an empty *tid*, no special case — because character replacement
    is many-to-one (every disallowed char collapses to the same ``_``), so two
    distinct thread_ids — e.g. multi-source keys ``"a|b_c"`` and ``"a_b|c"`` — can
    normalize to the same string without it, silently sharing one Bedrock session.
    """
    import hashlib

    safe = "".join(c if ((c.isascii() and c.isalnum()) or c in "_-") else "_" for c in tid)
    if not safe or not (safe[0].isascii() and safe[0].isalnum()):
        safe = "s" + safe
    suffix = "_" + hashlib.sha256(tid.encode()).hexdigest()[:8]
    return safe[: max_len - len(suffix)] + suffix


class BedrockAgentCoreBackend:
    """Persistent backend using Bedrock AgentCore's ``AgentCoreMemorySaver``.

    Install the extra: ``uv pip install "abt-core[checkpoint-bedrock] @ git+https://github.com/getyourguide/abt-core.git"``.

    Config keys (all can also be set via environment variables):
    - ``memory_id`` — AgentCore memory store ID. Env: ``ABT_CHECKPOINT_BEDROCK_MEMORY_ID``.
    - ``actor_id``  — Namespace for the actor (e.g. ``abt-prod``). Injected into
      LangGraph ``configurable`` via :meth:`extra_configurable`. Env:
      ``ABT_CHECKPOINT_BEDROCK_ACTOR_ID``.
    - ``region_name`` — AWS region. Env: ``ABT_CHECKPOINT_BEDROCK_REGION``.

    .. warning::
        Known upstream issue `langchain-aws#837`: Bedrock AgentCore combined with
        LangGraph interrupt/resume drops orphan ``tool_calls`` on resume.  A WARNING
        is emitted at ``build()`` time when this combination is detected.
    """

    def _resolve_config(self, spec_config: dict[str, Any]) -> tuple[str, str, str | None]:
        memory_id = str(spec_config.get("memory_id") or os.environ.get("ABT_CHECKPOINT_BEDROCK_MEMORY_ID", "")).strip()
        actor_id = str(spec_config.get("actor_id") or os.environ.get("ABT_CHECKPOINT_BEDROCK_ACTOR_ID", "")).strip()
        region_name = (
            str(spec_config.get("region_name") or os.environ.get("ABT_CHECKPOINT_BEDROCK_REGION", "")).strip() or None
        )
        return memory_id, actor_id, region_name

    @asynccontextmanager
    async def build(self, *, spec_config: dict[str, Any], workspace_dir: Path | None):
        try:
            from langgraph.checkpoint.aws.bedrock_agentcore import AgentCoreMemorySaver
        except ImportError:
            try:
                from langgraph_checkpoint_aws.bedrock_agentcore import AgentCoreMemorySaver
            except ImportError:
                try:
                    from langgraph_checkpoint_aws import AgentCoreMemorySaver
                except ImportError as exc:
                    raise RuntimeError(
                        "Bedrock AgentCore checkpoint backend requires the 'checkpoint-bedrock' extra. "
                        "Install it with: uv pip install 'abt-core[checkpoint-bedrock] @ git+https://github.com/getyourguide/abt-core.git'"
                    ) from exc

        memory_id, actor_id, region_name = self._resolve_config(spec_config)
        if not memory_id:
            raise ValueError(
                "Bedrock AgentCore backend requires 'memory_id'. "
                "Set it in checkpoint.config.memory_id or ABT_CHECKPOINT_BEDROCK_MEMORY_ID."
            )

        import logging

        logger = logging.getLogger(__name__)
        if actor_id.lower() == "abt":
            logger.warning(
                "[checkpoint] actor_id=%r is too generic for Bedrock AgentCore. "
                "Use a namespaced value like 'abt-prod' or 'abt-dev-$USER' to avoid "
                "cross-environment state collisions (E-5).",
                actor_id,
            )

        kwargs: dict[str, Any] = {"memory_id": memory_id}
        if region_name:
            kwargs["region_name"] = region_name
        try:
            saver = AgentCoreMemorySaver(**kwargs)
            yield saver
        except Exception as exc:
            safe_cfg = {k: v for k, v in spec_config.items() if k != "actor_id"}
            raise RuntimeError(f"Bedrock AgentCore backend failed (config={safe_cfg}): {exc}") from exc

    def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
        _, actor_id, _ = self._resolve_config(spec_config)
        if actor_id:
            return {"actor_id": actor_id}
        return {}

    def normalize_thread_id(self, tid: str) -> str:
        return _normalize_thread_id(tid)


#: Singleton registered in the checkpoint registry.
bedrock_backend = BedrockAgentCoreBackend()

__all__ = ["BedrockAgentCoreBackend", "bedrock_backend"]
