"""Wire agents to sources, exposures, retrievers; validate collisions."""

from __future__ import annotations

from typing import Any

from abt.artifacts.compile_workflow.types import (
    AgentResourcesPhaseResult,
    ContextPhaseResult,
    DiscoveryPhaseResult,
    SelectivePhaseResult,
    TemplateVarsPhaseResult,
    WirePhaseResult,
)
from abt.exposures import ExposureResource
from abt.log import get_logger

logger = get_logger(__name__)


def _validate_exposure_reachability(
    *, exposures: dict[str, ExposureResource], workflow_resources: dict[str, Any]
) -> None:
    """An exposure is reachable when it appears as an ``"exposure"``-kind node in some
    workflow's own edge graph — the workflow-node replacement for the old ``agent.exposures:``
    scan."""
    from abt.workflows import resolve_workflow_node_kinds

    known_exposures = set(exposures)
    reachable: set[str] = set()
    for workflow in workflow_resources.values():
        # Workflows are already validated by this point (discovery phase) — every node name
        # resolves to exactly one catalog, so an empty `known_agents` is fine: it only changes
        # the default fallback classification for non-exposure names, which this scan ignores.
        node_kinds = resolve_workflow_node_kinds(workflow, known_agents=set(), known_exposures=known_exposures)
        reachable.update(name for name, kind in node_kinds.items() if kind == "exposure")

    for exp in exposures.values():
        if exp.adhoc_only:
            continue
        if exp.name in reachable:
            continue
        raise ValueError(
            f"Exposure '{exp.name}' is unreachable: wire it into a workflow's edges as an "
            "exposure sink node ([<agent>, <exposure>], [<exposure>, END]), or set "
            "adhoc_only: true for CLI-only dispatch."
        )


def _simulate_middleware_stack(node: Any, project_config: Any) -> list[dict[str, Any]]:
    """Reproduce the exact project -> agent middleware merge order
    ``_resolve_middleware_declarations`` uses at run time, without rendering Jinja
    in config values (irrelevant to ordering, and may reference vars only ever
    supplied via ``--vars`` at actual dispatch time — rendering them here would
    raise a false-positive compile error unrelated to middleware ordering).
    """
    from abt.middleware.resolver import framework_default_middleware, merge_middleware_layers, parse_middleware_list

    base = framework_default_middleware()
    for raw in (
        project_config.middleware if project_config is not None else None,
        getattr(node, "middleware", None),
    ):
        parsed = parse_middleware_list(raw)
        if parsed is not None:
            base = merge_middleware_layers(base, parsed)
    return base


def _validate_full_middleware_cascades(discovery: DiscoveryPhaseResult) -> None:
    """Fail compile when an agent's merged middleware stack has contradictory ordering constraints.

    abt orders middleware itself (``order_middleware``), so the only ordering failure left is a
    contradiction between project-local or third-party constraints. It only shows once the
    project, ``agents.<name>`` and frontmatter layers are composed, so every agent is simulated
    standalone (the ``abt run -s agent`` path) and a bad combination surfaces at ``abt compile``,
    not at the first real dispatch.
    """
    from abt.exceptions import CompilationError
    from abt.middleware.registry import order_middleware

    providers_dir = discovery.project_ctx.project_root / "middlewares"

    for agent_name, node in discovery.nodes.items():
        project_config = discovery.project_config
        scoped_config = project_config.for_agent(agent_name) if project_config is not None else None
        try:
            stack = _simulate_middleware_stack(node, scoped_config)
        except ValueError as exc:
            raise CompilationError(
                f"Agent {agent_name!r}: invalid middleware declaration: {exc}", code="E_INVALID_MIDDLEWARE"
            ) from exc
        try:
            order_middleware(stack, providers_dir=providers_dir)
        except ValueError as exc:
            raise CompilationError(f"Agent {agent_name!r}: {exc}", code="E_MIDDLEWARE_ORDERING") from exc


def _assert_manifest_resource_collisions(
    *,
    prompt_resources: dict[str, Any],
    agent_resources: dict[str, Any],
    context_resources: list[Any],
) -> None:
    collisions = set(prompt_resources) & set(agent_resources)
    if collisions:
        raise ValueError(
            "Prompt name(s) collide with agent name(s): "
            + ", ".join(sorted(collisions))
            + " — rename the agent or the prompt key (path under prompts/ without .md)."
        )

    ctx_names = {c.name for c in context_resources}
    bad_ctx_agents = ctx_names & set(agent_resources)
    if bad_ctx_agents:
        raise ValueError(
            "Context name(s) collide with agent name(s): "
            + ", ".join(sorted(bad_ctx_agents))
            + " — rename the context file or the agent."
        )
    bad_ctx_prompts = ctx_names & set(prompt_resources)
    if bad_ctx_prompts:
        raise ValueError(
            "Context name(s) collide with prompt name(s): "
            + ", ".join(sorted(bad_ctx_prompts))
            + " — rename the context file or the prompt."
        )


def run_wire_phase(
    discovery: DiscoveryPhaseResult,
    template_vars: TemplateVarsPhaseResult,
    context_phase: ContextPhaseResult,
    agents: AgentResourcesPhaseResult,
    selective: SelectivePhaseResult,
) -> WirePhaseResult:
    """Apply cross-reference validation rules before manifest assembly."""
    from abt.artifacts.agent_wire import wire_agent_io, wire_workflow_triggers
    from abt.exceptions import CompilationError

    exposure_resources = template_vars.exposure_resources
    try:
        agent_resources = wire_agent_io(
            agents.agent_resources,
            retriever_resources=discovery.retriever_resources,
            transformer_resources=discovery.transformer_resources,
        )
        wire_workflow_triggers(discovery.workflow_resources, trigger_resources=discovery.trigger_resources)
    except CompilationError:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise CompilationError(str(exc)) from exc

    if exposure_resources:
        _validate_exposure_reachability(exposures=exposure_resources, workflow_resources=discovery.workflow_resources)
    logger.info(
        "[COMPILE] Resources resolved: prompts=%d sources=%d exposures=%d",
        len(context_phase.prompt_resources),
        len(discovery.source_resources),
        len(exposure_resources),
    )

    _assert_manifest_resource_collisions(
        prompt_resources=context_phase.prompt_resources,
        agent_resources=agent_resources,
        context_resources=context_phase.context_resources,
    )
    _validate_full_middleware_cascades(discovery)
    return WirePhaseResult(
        agent_resources=agent_resources,
        prompt_resources=context_phase.prompt_resources,
        exposure_resources=exposure_resources,
    )
