"""Discover agents, sources, exposures, workflows, MCP tools."""

from __future__ import annotations

from pathlib import Path

from abt.artifacts.compile_workflow.phase_agents import resource_to_node
from abt.artifacts.compile_workflow.types import CompileRequest, DiscoveryPhaseResult
from abt.artifacts.context_workflow import _discover_local_context_files
from abt.artifacts.discovery import AgentDiscovery
from abt.artifacts.models import AgentResource
from abt.artifacts.prompts import discover_prompt_markdown_files
from abt.core.handlers.discovery import discover_handlers
from abt.exposures import discover_exposures
from abt.log import get_logger
from abt.project import ProjectConfig, ProjectContext
from abt.retrievers.discovery import discover_retrievers
from abt.runtime.agent_node import AgentNode
from abt.sources import apply_abt_yaml_source_overrides, discover_sources
from abt.transformers.discovery import discover_transformers
from abt.triggers import discover_triggers
from abt.workflows import discover_workflows

logger = get_logger(__name__)


def _build_dag_maps(nodes: dict[str, AgentNode]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Compute bidirectional dependency maps from agent nodes' ``subagents:`` edges.

    ``workflows/*.yaml`` holds all branch topology; ``subagents:`` is the only agent-to-agent edge
    kind left.
    """
    parent_map: dict[str, list[str]] = {n: [] for n in nodes}
    child_map: dict[str, list[str]] = {n: [] for n in nodes}
    for name, node in nodes.items():
        for dep_name, _ in node.iter_activates_items():
            if dep_name in nodes:
                parent_map[name].append(dep_name)
                child_map[dep_name].append(name)
    return parent_map, child_map


def _loom_resource_to_node(resource: AgentResource, *, project_root: Path) -> AgentNode:
    """Convert a validated upstream ``AgentResource`` into a local capability node.

    Delegates to :func:`~abt.artifacts.compile_workflow.phase_agents.resource_to_node` — the same AgentResource ->
    AgentNode conversion used for locally-compiled agents — instead of hand-rolling a
    second, weaker one field-by-field. ``activates`` is dropped first: loom
    agents are opaque capability edges in *this* project's DAG (their own
    upstream dependencies, if any, are peer-project-local names that don't
    exist here); :func:`~abt.loom.resolver.resolve_loom`'s circular-ref check runs on the
    unmodified resource before this conversion, so cross-project dependency
    cycles are still caught. Refuses an upstream agent with no usable prompt (see
    ``AgentResource.is_runnable``) rather than letting ``resource_to_node`` fail with a raw
    pydantic error.
    """
    if not resource.is_runnable:
        from abt.exceptions import CompilationError

        raise CompilationError(
            f"Loom: upstream agent '{resource.name}' carries no usable prompt in the published "
            "manifest, so it cannot be imported.",
            code="E_LOOM_AGENT_NOT_COMPILED",
            hint=(
                "The upstream project published with `strip_prompts: true`. Consume this agent "
                "with `mode: remote`, or ask the upstream project to publish prompts."
            ),
        )
    if resource.activates:
        resource = resource.model_copy(update={"activates": []})
    return resource_to_node(resource, project_root)


def run_discovery_phase(request: CompileRequest) -> DiscoveryPhaseResult:
    """Scan project tree and produce raw resource maps plus DAG structure."""
    root = request.project_root.absolute()
    project_name = root.name
    logger.info("[COMPILE] Starting manifest compile for project=%s", root)

    if request.project_ctx is not None:
        project_ctx = request.project_ctx
    else:
        project_ctx = ProjectContext.from_root(root)
    project_ctx.apply_env()
    # Always parsed inside the compile (never handed in): its ``env_var()`` reads must land in
    # the compile's env fingerprint, and ``var()`` must see this compile's ``--vars``.
    project_config = ProjectConfig.from_abt_yaml(root, cli_vars=request.cli_vars)

    manifest_obj = AgentDiscovery(agents_dir=project_ctx.agents_dir, base_dir=root)
    nodes = manifest_obj.discover()
    logger.info("[COMPILE] Discovered %d local agents", len(nodes))

    from abt.loom.resolver import resolve_loom

    loom_agents = resolve_loom(root)
    if loom_agents:
        for qname, resource in loom_agents.items():
            if qname in nodes:
                logger.warning(
                    "[COMPILE] Loom: skipping upstream agent '%s' — local agent with same name takes priority",
                    qname,
                )
                continue
            nodes[qname] = _loom_resource_to_node(resource, project_root=root)
        logger.info("[COMPILE] Loom: injected %d upstream agent(s)", len(loom_agents))

    manifest_obj.nodes = nodes

    # Discover sources and prompts early so workflow validation can use their names.
    source_resources = discover_sources(
        project_ctx.sources_dir,
        project_name=project_name,
        project_root=root,
    )
    source_resources = apply_abt_yaml_source_overrides(source_resources, root)

    prompt_resources = discover_prompt_markdown_files(
        project_ctx.prompts_dir,
        project_name=project_name,
        project_root=root,
    )

    exposure_resources = discover_exposures(
        project_ctx.exposures_dir,
        project_name=project_name,
        project_root=root,
    )

    # Workflow validation runs before validate_dag() so a bad workflows/*.yaml raises an
    # E_WORKFLOW_* error, never a confusing agent-DAG error . WorkflowResource stays the sole source of truth for workflow topology —
    # agent nodes are never mutated with workflow edges, so validate_dag() below (and the
    # parent/child maps built from it) remain unaware of workflows entirely at this stage.
    workflow_resources = discover_workflows(
        root,
        project_name=project_name,
        known_agents=set(nodes),
        known_sources=set(source_resources),
        known_prompts=set(prompt_resources),
        known_exposures=set(exposure_resources),
        workflows_dir=project_ctx.workflows_dir,
    )
    if workflow_resources:
        logger.info("[COMPILE] Discovered %d workflow(s)", len(workflow_resources))

    manifest_obj.validate_dag()

    project_ctx.validate_mcps_path()
    from abt.packages.validation import validate_agent_package_tool_specs

    validate_agent_package_tool_specs(root, nodes, packages=project_config.packages)
    if project_ctx.mcps_dir.is_dir():
        from abt.mcps.registry import configure_mcp_sources

        # Cheap path registration only — resolving configs (env_var substitution),
        # validating, prefetching and discovering tools needs credentials and is
        # deferred to the post-selective ``run_mcp_validation_phase`` so it can be
        # scoped to only the sources the compile selector's agents actually use.
        configure_mcp_sources(project_ctx.mcps_dir, clear_existing=True, project_root=project_ctx.project_root)
    # Populated later by run_mcp_validation_phase (mutated in place on this result).
    discovered_tools: dict[str, list[dict[str, str]]] = {}

    retriever_resources = discover_retrievers(
        project_ctx.retrievers_dir,
        project_name=project_name,
        project_root=root,
    )
    transformer_resources = discover_transformers(
        project_ctx.transformers_dir,
        project_name=project_name,
        project_root=root,
    )
    trigger_resources = discover_triggers(
        project_ctx.triggers_dir,
        project_name=project_name,
        project_root=root,
    )
    from abt.project import warn_unknown_scoped_abt_yaml_blocks

    warn_unknown_scoped_abt_yaml_blocks(root, known_agents=set(nodes))
    local_context_raw = _discover_local_context_files(root / "context")
    parent_map, child_map = _build_dag_maps(nodes)

    handler_result = discover_handlers(project_ctx.handlers_dir)
    for err in handler_result.import_errors:
        logger.warning("[COMPILE] %s", err)

    return DiscoveryPhaseResult(
        project_name=project_name,
        project_ctx=project_ctx,
        project_config=project_config,
        nodes=nodes,
        prompt_resources=prompt_resources,
        source_resources=source_resources,
        exposure_resources=exposure_resources,
        retriever_resources=retriever_resources,
        transformer_resources=transformer_resources,
        trigger_resources=trigger_resources,
        workflow_resources=workflow_resources,
        local_context_raw=local_context_raw,
        parent_map=parent_map,
        child_map=child_map,
        discovered_tools=discovered_tools,
        handler_registry=handler_result.registry,
    )
