"""Declarative agent configuration dataclass."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import BaseMessage
from pydantic import BaseModel

from abt.contracts.confirmation import ConfirmationPolicy
from abt.contracts.handlers import HandlerUseSiteRef
from abt.infra.llm.tool_result_cache import ToolResultCache
from abt.infra.tool_runtime import ToolRuntimePolicy

__all__ = ["AgentConfig"]


@dataclass
class AgentConfig:
    """Declarative definition of one agent."""

    name: str
    system_prompt: str
    few_shots: list[BaseMessage] = field(default_factory=list)
    tools: list[Any] = field(default_factory=list)
    subagents: list[Any] = field(default_factory=list)
    origin: str = "local"
    skills: list[str] = field(default_factory=list)
    skill_allowlist: dict[str, frozenset[str]] | None = None
    model_id: str | None = None
    model_kwargs: dict[str, Any] = field(default_factory=dict)
    recursion_limit: int | None = None
    graceful_timeout_seconds: float | None = None
    synthesis_model: dict[str, Any] | None = None
    hard_timeout_seconds: float | None = None
    output_schema: type[BaseModel] | None = None
    strict_tools: bool = False
    offload_binary_content: bool = False
    expose_fs_tools: bool = False
    general_purpose_enabled: bool | None = None
    on_success: tuple[HandlerUseSiteRef, ...] = ()
    on_failure: tuple[HandlerUseSiteRef, ...] = ()
    tool_confirmations: dict[str, ConfirmationPolicy] = field(default_factory=dict)
    tool_runtimes: dict[str, ToolRuntimePolicy] = field(default_factory=dict)
    tool_result_cache: ToolResultCache | None = None
    #: Resolved middleware declarations (list of {name: config} dicts) from the priority cascade.
    middleware_declarations: list[dict[str, Any]] = field(default_factory=list)
    #: Hard wall-clock cap (seconds) for a background subagent's run — see
    #: `abt.runtime.effective_config.resolve_subagent_timeout_seconds`.
    subagent_timeout_seconds: float | None = 900.0
    #: Static free-form key/value pairs stamped onto this agent's trace span metadata.
    #: See ``AgentSpecCore.meta`` (agent_spec.py) — this is its runtime-resolved copy.
    meta: dict[str, Any] = field(default_factory=dict)
    #: Static tags stamped onto this agent's trace span. Same source field abt's docs
    #: site already uses for the Catalog tag filter (``AgentSpecCore.tags``); this is
    #: its runtime-resolved copy, threaded to ``RunnableConfig["tags"]``.
    tags: list[str] = field(default_factory=list)
