"""Typed I/O between compile workflow phases."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from abt.artifacts.models import AgentResource, ContextResource, PromptResource, WritableManifest
from abt.checkpoint.execute_context import CheckpointExecuteContext
from abt.context import VarCallable
from abt.core.handlers.registry import HandlerRegistry
from abt.exposures import ExposureResource
from abt.project import ProjectConfig, ProjectContext
from abt.retrievers.discovery import RetrieverResource
from abt.runtime.agent_node import AgentNode
from abt.sources import SourceResource
from abt.transformers.discovery import TransformerResource
from abt.triggers import TriggerResource
from abt.workflows import WorkflowResource


@dataclass(slots=True)
class CompileRequest:
    """Immutable inputs for one manifest compile (public choke-layer input)."""

    project_root: Path
    cli_vars: dict[str, Any] | None = None
    compile_selector: str | None = None
    compile_prompt_stem: str | None = None
    lazy: bool | None = None
    #: Start MCP servers and fail on an unreachable one or a failed external-context / remote-skill fetch (else warn).
    live: bool = True
    #: When set, discovery reuses this instead of reloading from disk (bootstrap dedup).
    project_ctx: ProjectContext | None = None
    #: ``execute``/``checkpoint.is_first_turn()`` Jinja globals, resolved pre-compile by the
    #: caller (see :func:`abt.checkpoint.execute_context.resolve_checkpoint_execute_context`).
    #: ``None`` behaves like a not-executing compile (``execute=False``).
    checkpoint_execute_ctx: CheckpointExecuteContext | None = None


@dataclass(slots=True)
class DiscoveryPhaseResult:
    """Output of discovery: scan disk, configure MCPs, discover resources."""

    project_name: str
    project_ctx: ProjectContext
    project_config: ProjectConfig
    nodes: dict[str, AgentNode]
    prompt_resources: dict[str, PromptResource]
    source_resources: dict[str, SourceResource]
    exposure_resources: dict[str, ExposureResource]
    retriever_resources: dict[str, RetrieverResource]
    transformer_resources: dict[str, TransformerResource]
    trigger_resources: dict[str, TriggerResource]
    workflow_resources: dict[str, WorkflowResource]
    local_context_raw: dict[str, str]
    parent_map: dict[str, list[str]]
    child_map: dict[str, list[str]]
    discovered_tools: dict[str, list[dict[str, str]]]
    handler_registry: HandlerRegistry


@dataclass(slots=True)
class SelectivePhaseResult:
    """Output of selective compile: optional ``-s`` narrowing for context and agent embedding."""

    selective_consumers: set[str] | None
    agents_to_compile_fully: frozenset[str]


@dataclass(slots=True)
class TemplateVarsPhaseResult:
    """Output of template vars: merged vars, callable, source/exposure config Jinja render."""

    merged_var_strings: dict[str, str]
    var_callable: VarCallable
    source_resources: dict[str, SourceResource]
    exposure_resources: dict[str, ExposureResource]


@dataclass(slots=True)
class ContextPhaseResult:
    """Output of context: resolved contexts, compiled prompts, disk materialization."""

    context_cache: dict[str, str]
    context_resources: list[ContextResource]
    prompt_resources: dict[str, PromptResource]
    #: ``context_name -> (provider_dir, safe_stem)`` matching on-disk ``target/context/`` layout.
    context_file_index: dict[str, tuple[str, str]]


@dataclass(slots=True)
class AgentResourcesPhaseResult:
    """Output of the agent-resources step: agent resources + context file index for Jinja."""

    agent_resources: dict[str, AgentResource]
    context_file_index: dict[str, tuple[str, str]]


@dataclass(slots=True)
class WirePhaseResult:
    """Output of wiring: cross-resource wiring and collision / reachability checks."""

    agent_resources: dict[str, AgentResource]
    prompt_resources: dict[str, PromptResource]
    exposure_resources: dict[str, ExposureResource]


@dataclass(slots=True)
class CompileContext:
    """Mutable workflow state: request plus each phase result (for inspection / tests)."""

    request: CompileRequest
    discovery: DiscoveryPhaseResult | None = None
    selective: SelectivePhaseResult | None = None
    template_vars: TemplateVarsPhaseResult | None = None
    context_phase: ContextPhaseResult | None = None
    agents: AgentResourcesPhaseResult | None = None
    wired: WirePhaseResult | None = None
    manifest: WritableManifest | None = None
