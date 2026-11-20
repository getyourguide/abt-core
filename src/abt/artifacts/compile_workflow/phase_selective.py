"""Compute selective compile consumers (``-s``) and prompt closure extensions."""

from __future__ import annotations

from abt.artifacts.compile_workflow.types import DiscoveryPhaseResult, SelectivePhaseResult
from abt.artifacts.context_workflow import _agents_in_upstream_delegation_scope
from abt.log import get_logger
from abt.runtime.agent_node import AgentNode
from abt.workflows import WorkflowResource

logger = get_logger(__name__)


def _selective_prompt_consumer_key(stem: str, prompt_resources: dict[str, object]) -> str | None:
    """Map an agent/transformer prompt stem to a ``prompt:<key>`` selective consumer."""
    key = (stem or "").strip()
    if not key or "/" in key:
        return None
    matches = [k for k in prompt_resources if k == key or k.endswith(f"/{key}")]
    if len(matches) != 1:
        return None
    return f"prompt:{matches[0]}"


def _workflow_selector_consumers(
    *,
    selector: str,
    workflow_name: str,
    parent_map: dict[str, list[str]],
    workflow_resources: dict[str, WorkflowResource],
    agent_names: frozenset[str],
    prompt_names: frozenset[str] = frozenset(),
) -> tuple[set[str] | None, frozenset[str]]:
    """Resolve a ``workflow:<name>`` selector to the union of its nodes' upstream closures.

    Exactly what ``abt run -s <node>`` would compile, once per node. There is no separate scope
    channel — the ``agents_to_compile_fully`` set this produces IS the scope every downstream
    consumer reads (``required_scope_from_manifest``, ``phase_mcp_validation``).
    """
    from abt.selector import full_upstream_closure
    from abt.workflows import workflow_agent_names

    workflow = workflow_resources.get(workflow_name)
    if workflow is None:
        known = ", ".join(sorted(workflow_resources)) or "(none)"
        raise ValueError(f"Unknown workflow in selector {selector!r}: {workflow_name!r}. Known workflows: {known}")

    agents_closure = frozenset(
        agent for node_name in workflow_agent_names(workflow) for agent in full_upstream_closure(node_name, parent_map)
    )
    # Prompt NODES need their own `prompt:<name>` consumer key. `workflow_agent_names` returns
    # every non-sentinel node regardless of kind (agents, prompts, sources, exposures,
    # transformers); only the agents among them become `agent:<name>` consumers below. A prompt
    # without its `prompt:<name>` key keeps its RAW body as `compiled_content`, so every
    # `var()` / `context()` in it reaches the model as literal Jinja. Prompt bodies reach the
    # closure only through workflow nodes.
    prompt_consumers = {f"prompt:{n}" for n in workflow_agent_names(workflow) if n in prompt_names}
    if not agents_closure:
        # A workflow built only from START/END and literal `respond:` terminals has no agent
        # nodes at all. It needs NO MCP sources — the empty scope is exactly right:
        # returning `None` here would restore "no selector, validate everything", re-opening the
        # bug this PR fixes). The empty (not None) selection is fine: nothing narrows the
        # manifest any more, so an agent-less workflow simply compiles no agent fully.
        logger.debug(
            "[COMPILE] Workflow selector %r has no agent nodes; scoping to nothing (no MCP sources needed)",
            selector,
        )
        return set(prompt_consumers), frozenset()
    # The closure also holds the workflow's sources, exposures and transformers; only agents are context consumers.
    return {f"agent:{a}" for a in agents_closure if a in agent_names} | prompt_consumers, agents_closure


def _build_selective_compile_consumers(
    *,
    nodes: dict[str, AgentNode],
    parent_map: dict[str, list[str]],
    compile_selector: str | None,
    workflow_resources: dict[str, WorkflowResource],
    prompt_names: frozenset[str] = frozenset(),
) -> tuple[set[str] | None, frozenset[str]]:
    """Return ``(context_consumers, agents_to_compile_fully)`` or ``(None, ())`` for full compile.

    Only *compile_selector* (``-s``) narrows scope. The closure agents' own ``prompts:`` files
    (and any ``transformers:`` prompt stems) are folded in by :func:`run_selective_phase`.
    """
    from abt.selector import select_from_discovery, split_workflow_selector

    if not (compile_selector and compile_selector.strip()):
        return None, frozenset()

    selector = compile_selector.strip()

    # `abt dispatch -s <workflow>` / `abt chat <workflow>` thread an EXPLICIT `workflow:<name>`
    # sigil here (mirroring the existing `tag:` sigil). Kind is never inferred from a bare
    # string: names are unique only within each kind, so a bare `foo` stays an agent selector
    # even when a workflow `foo` also exists — that's what keeps `abt run -s foo` running the
    # agent while `abt dispatch -s foo` runs the workflow, with no hidden precedence rule and no
    # shared partial-parse cache key between the two.
    workflow_name = split_workflow_selector(selector)
    if workflow_name is not None:
        return _workflow_selector_consumers(
            selector=selector,
            workflow_name=workflow_name,
            parent_map=parent_map,
            workflow_resources=workflow_resources,
            agent_names=frozenset(nodes),
            prompt_names=prompt_names,
        )

    agent_tags = {n: list(node.tags) for n, node in nodes.items()}
    sa = select_from_discovery(
        agent_tags=agent_tags,
        raw_selector=selector,
    )
    # The (possibly depth-limited, per `-s N+agent`) upstream `needs:` closure of the
    # originally selected agent — `_agents_in_upstream_delegation_scope` already walks
    # plain `needs:` edges to a fixed point, respecting that depth limit. Now that
    # Every remaining agent-to-agent edge is already covered by the closure above.
    agents_closure = frozenset(_agents_in_upstream_delegation_scope(sa, parent_map))
    consumers = {f"agent:{a}" for a in agents_closure}
    return consumers, agents_closure


def run_selective_phase(
    discovery: DiscoveryPhaseResult,
    *,
    compile_selector: str | None,
    compile_prompt_stem: str | None,
) -> SelectivePhaseResult:
    """Narrow context / embedding scope when *compile_selector* is set."""
    selective_consumers, agents_to_compile_fully = _build_selective_compile_consumers(
        nodes=discovery.nodes,
        parent_map=discovery.parent_map,
        compile_selector=compile_selector,
        workflow_resources=discovery.workflow_resources,
        prompt_names=frozenset(discovery.prompt_resources),
    )
    if selective_consumers is not None:
        logger.debug(
            "[COMPILE] Selective compile enabled (selector=%r, closure_agents=%d)",
            compile_selector,
            len(agents_to_compile_fully),
        )
    if selective_consumers is not None and agents_to_compile_fully:
        prompt_consumers: set[str] = set()
        for name in agents_to_compile_fully:
            node = discovery.nodes.get(name)
            if node is None:
                continue
            for ref in node.transformers:
                transformer = discovery.transformer_resources.get(ref.ref)
                if transformer is not None and transformer.prompt_ref:
                    key = _selective_prompt_consumer_key(transformer.prompt_ref, discovery.prompt_resources)
                    if key:
                        prompt_consumers.add(key)
        if prompt_consumers:
            selective_consumers = selective_consumers | prompt_consumers
    prompt_stem = (compile_prompt_stem or "").strip()
    if selective_consumers is not None and prompt_stem and prompt_stem in discovery.prompt_resources:
        selective_consumers = selective_consumers | {f"prompt:{prompt_stem}"}
    return SelectivePhaseResult(
        selective_consumers=selective_consumers,
        agents_to_compile_fully=agents_to_compile_fully,
    )
