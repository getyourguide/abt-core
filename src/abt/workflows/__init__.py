"""``workflows/*.yaml`` IR: schema, loader, validation.

One workflow definition per file under a ``workflows/`` directory —
the same convention as ``agents/``, ``sources/``, ``exposures/``, and ``triggers/``: any
filename, scanned recursively (subdirectory depth never affects identity), a resource name
that defaults to the filename stem and can be overridden with an explicit ``name:`` key. This
module builds only the foundational IR — schema, loader, and validation — not the executor
(that walks these edges at run time) and not ``abt graph``/CLI wiring.

Model conventions mirror :mod:`abt.triggers`: a frozen pydantic resource class, a
``unique_id``, a ``source_path``, and :class:`~abt.exceptions.ManifestError` with a ``code=``
for every validation failure. Stem-as-default-name mirrors
:func:`abt.artifacts.discovery.AgentDiscovery` (``frontmatter["name"] = md_path.stem`` when no
explicit ``name:`` is present).

``WorkflowResource`` is the sole source of truth for workflow topology — agent nodes are
never mutated with workflow edges, and agent-level ``validate_dag()`` stays unaware of
workflows entirely.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from abt.exceptions import ManifestError
from abt.infra.ignore import filter_discovered_paths
from abt.infra.suggest import did_you_mean
from abt.runtime.agent_spec import ResourceRef
from abt.workflows.desugar import desugar_steps, parse_edges
from abt.workflows.schema import (
    END,
    RESERVED_NODE_NAMES,
    START,
    ConditionCase,
    Edge,
    PlainEdge,
    RawWorkflowDef,
)

__all__ = [
    "WorkflowResource",
    "discover_workflow_names",
    "discover_workflows",
    "discover_workflows_dir",
    "raw_workflow_files",
    "resolve_workflow_entry_node",
    "resolve_workflow_node_kinds",
    "validate_workflow",
    "workflow_agent_edge_branches",
    "workflow_agent_edges",
    "workflow_agent_names",
]

#: Comparison symbols for a conditional edge's docs-facing label — mirrors
#: :data:`abt.runtime.routing_common.CONDITION_OPS`'s key set.
_OP_SYMBOLS = {
    "gt": ">",
    "gte": "≥",
    "lt": "<",
    "lte": "≤",
    "eq": "=",
    "ne": "≠",
    "in": "in",
    "not_in": "not in",
}


def _condition_label(cond: ConditionCase) -> str:
    symbol = _OP_SYMBOLS.get(cond.op, cond.op)
    return f"{cond.field} {symbol} {cond.value}"


class WorkflowResource(BaseModel):
    """Serialisable, validated workflow definition loaded from ``workflows/*.yaml``."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    unique_id: str  # "workflow.<project>.<name>"
    name: str
    description: str = ""
    trigger: ResourceRef | None = None
    max_iterations: int | None = None
    token_budget_scope: Literal["run", "thread"] | None = None
    edges: tuple[Edge, ...] = Field(default_factory=tuple)
    tags: tuple[str, ...] = Field(default_factory=tuple)
    source_path: str


def raw_workflow_files(workflows_dir: Path, *, project_root: Path) -> list[tuple[str, dict[str, Any], Path]]:
    """Scan ``workflows_dir/**/*.y(a)ml`` recursively for ``(name, raw_body, path)`` triples.

    Directory nesting never affects the resolved name — only the filename stem does (mirrors
    :class:`~abt.artifacts.discovery.AgentDiscovery`'s ``md_path.stem`` default), overridable
    with an explicit top-level ``name:`` key in the file.
    """
    if not workflows_dir.is_dir():
        return []
    # ``.absolute()`` (not ``.resolve()``) keeps a symlinked root logical, same convention as
    # ``ProjectContext`` — callers may pass a relative or CLI-raw root, but every scanned path
    # below is already absolute (``workflows_dir`` itself is), so ``relative_to`` needs this
    # normalized too or it raises on a non-absolute *project_root*.
    project_root = project_root.absolute()
    files = filter_discovered_paths(
        sorted(list(workflows_dir.rglob("*.yaml")) + list(workflows_dir.rglob("*.yml"))),
        project_root,
    )
    out: list[tuple[str, dict[str, Any], Path]] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            continue
        rel = path.relative_to(project_root)
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ManifestError(f"Failed to parse {rel}: {exc}", code="E_INVALID_RESOURCE_YAML") from exc
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise ManifestError(
                f"{rel} must be a YAML mapping (got {type(raw).__name__})",
                code="E_INVALID_RESOURCE_YAML",
            )
        raw_name = raw.get("name")
        if raw_name is not None and (not isinstance(raw_name, str) or not raw_name.strip()):
            raise ManifestError(f"{rel}: 'name' must be a non-empty string", code="E_INVALID_RESOURCE_YAML")
        name = str(raw_name).strip() if raw_name else path.stem
        out.append((name, raw, path))
    return out


def discover_workflow_names(workflows_dir: Path, *, project_root: Path) -> set[str]:
    """Every workflow name declared under *workflows_dir* — the raw scan, not the validated IR.

    Used by the dispatch-selection choke point (:func:`abt.runner.preparation._workflow_names`)
    to answer "is this name a workflow?" cheaply, before a full compile exists.
    """
    return {name for name, _raw, _path in raw_workflow_files(workflows_dir, project_root=project_root)}


def _iter_targets_with_branch(
    edge: Edge,
) -> list[tuple[str | None, str | None, str | None, str | None]]:
    """Return ``(agent, response, branch, label)`` for every destination an edge can reach.

    ``branch`` is ``"condition"``/``"default"`` for a :class:`~abt.workflows.schema.
    ConditionalEdge` target, else ``None`` for a plain edge's single target — lets docs
    rendering tell a conditional/default destination from an
    unconditional one, which :func:`_iter_targets`/:func:`workflow_agent_edges` intentionally
    collapse away for consumers that don't care (the executor, the agent-membership walk).
    """
    if isinstance(edge, PlainEdge):
        return [(edge.target, None, None, None)]
    out = [(c.target.agent, c.target.response, "condition", _condition_label(c)) for c in edge.conditions]
    out.append((edge.default.agent, edge.default.response, "default", "default"))
    return out


def _iter_targets(edge: Edge) -> list[tuple[str | None, str | None]]:
    """Return ``(agent, response)`` pairs for every destination an edge can reach."""
    return [(agent, response) for agent, response, _branch, _label in _iter_targets_with_branch(edge)]


def _describe_validation_error(exc: ValidationError) -> str:
    """One line per problem: where it is, with a closest-key suggestion for a key the schema does not have."""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err["loc"])
        if err["type"] == "extra_forbidden":
            msg = "unknown key."
            if len(err["loc"]) == 1:
                known = sorted(RawWorkflowDef.model_fields)
                msg += f"{did_you_mean(str(err['loc'][-1]), known)} Valid keys: {', '.join(known)}."
        else:
            msg = err["msg"]
        parts.append(f"{loc}: {msg}" if loc else msg)
    return " | ".join(parts)


def _build_workflow(name: str, raw: dict[str, Any], *, project_name: str, source_path: str) -> WorkflowResource:
    try:
        parsed = RawWorkflowDef.model_validate(raw)
    except ValidationError as exc:
        raise ManifestError(
            f"Workflow '{name}' ({source_path}): {_describe_validation_error(exc)}", code="E_WORKFLOW_INVALID_EDGE"
        ) from exc

    has_steps = parsed.steps is not None
    has_edges = parsed.edges is not None
    if has_steps and has_edges:
        raise ManifestError(
            f"Workflow '{name}' declares both 'steps:' and 'edges:' — exactly one is required",
            code="E_WORKFLOW_DUAL_FORM",
        )
    if not has_steps and not has_edges:
        raise ManifestError(
            f"Workflow '{name}' declares neither 'steps:' nor 'edges:' — exactly one is required",
            code="E_WORKFLOW_MISSING_FORM",
        )

    edges: list[Edge]
    if has_steps:
        edges = list(desugar_steps(parsed.steps or [], workflow_name=name))
    else:
        edges = parse_edges(parsed.edges or [], workflow_name=name)

    return WorkflowResource(
        unique_id=f"workflow.{project_name}.{name}",
        name=name,
        description=parsed.description,
        trigger=parsed.trigger,
        max_iterations=parsed.max_iterations,
        token_budget_scope=parsed.token_budget_scope,
        edges=tuple(edges),
        tags=tuple(parsed.tags),
        source_path=source_path,
    )


def workflow_agent_names(workflow: WorkflowResource) -> tuple[str, ...]:
    """Every real agent node *workflow* touches, in first-seen declaration order.

    Excludes the ``START``/``END`` sentinels and any ``{respond: ...}`` literal terminal —
    those are edge terminals, never scheduled as nodes (see :class:`~abt.workflows.schema.
    EdgeTarget`). Used by the docs site's Lineage tab to decide which agents belong
    to this workflow's group.
    """
    seen: dict[str, None] = {}
    for edge in workflow.edges:
        if edge.source not in (START, END):
            seen.setdefault(edge.source, None)
        for agent, _response in _iter_targets(edge):
            if agent is not None and agent not in (START, END):
                seen.setdefault(agent, None)
    return tuple(seen)


def workflow_agent_edges(workflow: WorkflowResource) -> tuple[tuple[str, str], ...]:
    """``(source, target)`` pairs between real agent nodes only, in declaration order.

    Excludes edges touching ``START``/``END`` or a ``{respond: ...}`` literal terminal — this
    is the agent-to-agent topology the docs site's Lineage tab draws for a workflow,
    matching what ``abt graph`` renders for the same workflow.
    """
    out: list[tuple[str, str]] = []
    for edge in workflow.edges:
        source = edge.source
        if source == START:
            continue
        for agent, _response in _iter_targets(edge):
            if agent is not None and agent != END:
                out.append((source, agent))
    return tuple(out)


def workflow_agent_edge_branches(
    workflow: WorkflowResource,
) -> tuple[tuple[str, str, str | None, str | None], ...]:
    """``(source, target, branch, label)`` between real agent nodes only, in declaration order.

    Same agent-to-agent topology as :func:`workflow_agent_edges`, plus which edges belong to a
    conditional-edge group: ``branch`` is ``"condition"``/``"default"``, else ``None`` for a
    plain edge; ``label`` is a human-readable condition (e.g. ``"confidence_score ≥ 0.7"``) or
    ``"default"``, else ``None``. Used by the docs site's workflow graph to render a
    decision node between a conditional edge's source and its branch targets, instead of
    drawing them as an ambiguous parallel fan-out.
    """
    out: list[tuple[str, str, str | None, str | None]] = []
    for edge in workflow.edges:
        source = edge.source
        if source == START:
            continue
        for agent, _response, branch, label in _iter_targets_with_branch(edge):
            if agent is not None and agent != END:
                out.append((source, agent, branch, label))
    return tuple(out)


def _reject_cross_catalog_collisions(workflow_name: str, catalogs: dict[str, set[str]]) -> None:
    """*catalogs* maps a label (``"agent"``/``"source"``/``"prompt"``/``"exposure"``) to its
    name set. Any name present in 2+ catalogs is ambiguous — a workflow node name must resolve
    to exactly one kind."""

    def _article(label: str) -> str:
        return "an" if label[:1] in "aeiou" else "a"

    seen: dict[str, str] = {}
    for label, names in catalogs.items():
        for name in names:
            if name in seen and seen[name] != label:
                raise ManifestError(
                    f"Workflow '{workflow_name}': node name {name!r} is both "
                    f"{_article(seen[name])} {seen[name]} and {_article(label)} {label} — "
                    "workflow node names must be unique across the agents/, sources/, "
                    "prompts/, and exposures/ catalogs",
                    code="E_WORKFLOW_NODE_NAME_COLLISION",
                )
            seen[name] = label


def validate_workflow(
    workflow: WorkflowResource,
    *,
    known_agents: set[str],
    known_sources: set[str] = frozenset(),
    known_prompts: set[str] = frozenset(),
    known_exposures: set[str] = frozenset(),
) -> None:
    """Validate one workflow's desugared edge graph."""
    _reject_cross_catalog_collisions(
        workflow.name,
        {"agent": known_agents, "source": known_sources, "prompt": known_prompts, "exposure": known_exposures},
    )
    known_nodes = known_agents | known_sources | known_prompts | known_exposures
    all_sources: set[str] = set()
    all_agent_targets: set[str] = set()
    plain_pairs: set[tuple[str, str]] = set()
    conditional_keys: set[tuple[str, str, str, Any]] = set()

    for edge in workflow.edges:
        source = edge.source
        all_sources.add(source)
        if source == END:
            raise ManifestError(
                f"Workflow '{workflow.name}': edge from 'END' is invalid — END is a terminal sink",
                code="E_WORKFLOW_INVALID_EDGE",
            )
        if source != START and source not in known_nodes:
            raise ManifestError(
                f"Workflow '{workflow.name}': edge references unknown agent '{source}'",
                code="E_WORKFLOW_UNKNOWN_AGENT",
            )

        for agent, _response in _iter_targets(edge):
            if agent is None:
                continue
            if agent == START:
                raise ManifestError(
                    f"Workflow '{workflow.name}': edge into 'START' is invalid — START has no inbound edges",
                    code="E_WORKFLOW_INVALID_EDGE",
                )
            all_agent_targets.add(agent)
            if agent != END and agent not in known_nodes:
                raise ManifestError(
                    f"Workflow '{workflow.name}': edge references unknown agent '{agent}'",
                    code="E_WORKFLOW_UNKNOWN_AGENT",
                )

        if isinstance(edge, PlainEdge):
            pair = (edge.source, edge.target)
            if pair in plain_pairs:
                raise ManifestError(
                    f"Workflow '{workflow.name}': duplicate edge {list(pair)}",
                    code="E_WORKFLOW_DUPLICATE_EDGE",
                )
            plain_pairs.add(pair)
        else:
            for cond in edge.conditions:
                key = (edge.source, cond.field, cond.op, cond.value)
                if key in conditional_keys:
                    raise ManifestError(
                        f"Workflow '{workflow.name}': duplicate condition on '{edge.source}' "
                        f"({cond.field} {cond.op} {cond.value!r})",
                        code="E_WORKFLOW_DUPLICATE_EDGE",
                    )
                conditional_keys.add(key)

        # An exposure dispatches a side effect and is a sink — it may only route into
        # another exposure (a chain) or END, never back into an agent's turn.
        if edge.source in known_exposures:
            for agent, response in _iter_targets(edge):
                if agent != END and agent not in known_exposures:
                    target_desc = "a literal {respond: ...}" if response is not None else repr(agent)
                    raise ManifestError(
                        f"Workflow '{workflow.name}': exposure node {edge.source!r} routes into "
                        f"{target_desc}, which is not another exposure or END — an exposure "
                        "dispatches a side effect and cannot feed an agent's turn or a literal response",
                        code="E_WORKFLOW_INVALID_EXPOSURE_EDGE",
                    )

    if not any(e.source == START for e in workflow.edges):
        raise ManifestError(
            f"Workflow '{workflow.name}' has no entry: no edge starts from 'START'",
            code="E_WORKFLOW_NO_ENTRY",
        )

    # Forward adjacency (real agent nodes only; response targets terminate the path).
    forward: dict[str, set[str]] = {}
    forward_with_end: dict[str, set[str]] = {}
    for edge in workflow.edges:
        forward.setdefault(edge.source, set())
        forward_with_end.setdefault(edge.source, set())
        for agent, response in _iter_targets(edge):
            if agent is not None:
                forward[edge.source].add(agent)
                forward_with_end[edge.source].add(agent)
            elif response is not None:
                forward_with_end[edge.source].add(END)

    all_nodes = (all_sources | all_agent_targets) - RESERVED_NODE_NAMES

    # Rule check: every declared node must be reachable from START.
    reached: set[str] = set()
    frontier = [START]
    while frontier:
        node = frontier.pop()
        for nxt in forward.get(node, ()):
            if nxt not in reached and nxt != END:
                reached.add(nxt)
                frontier.append(nxt)
    unreachable = all_nodes - reached
    if unreachable:
        raise ManifestError(
            f"Workflow '{workflow.name}': node(s) unreachable from START: {sorted(unreachable)}",
            code="E_WORKFLOW_UNREACHABLE_NODE",
        )

    # Every node must have a path to END (through a real END edge or a response terminal).
    reverse: dict[str, set[str]] = {n: set() for n in all_nodes | {START, END}}
    for src, targets in forward_with_end.items():
        for tgt in targets:
            reverse.setdefault(tgt, set()).add(src)
    reaches_end: set[str] = set()
    frontier = [END]
    while frontier:
        node = frontier.pop()
        for prev in reverse.get(node, ()):
            if prev not in reaches_end:
                reaches_end.add(prev)
                frontier.append(prev)
    no_path = {n for n in all_nodes if n not in reaches_end}
    if no_path:
        raise ManifestError(
            f"Workflow '{workflow.name}': node(s) with no path to END: {sorted(no_path)}",
            code="E_WORKFLOW_NO_PATH_TO_END",
        )

    # Cycle detection among real agent nodes only (max_iterations budget rules).
    has_cycle = _has_cycle(forward, all_nodes)
    if has_cycle and workflow.max_iterations is None:
        raise ManifestError(
            f"Workflow '{workflow.name}' contains a cycle but declares no 'max_iterations' budget",
            code="E_WORKFLOW_CYCLE_NO_BUDGET",
        )
    if not has_cycle and workflow.max_iterations is not None:
        raise ManifestError(
            f"Workflow '{workflow.name}' declares 'max_iterations' but its graph is acyclic (unused budget)",
            code="E_WORKFLOW_BUDGET_UNUSED",
        )


def resolve_workflow_node_kinds(
    workflow: WorkflowResource,
    *,
    known_agents: set[str],
    known_sources: set[str] = frozenset(),
    known_prompts: set[str] = frozenset(),
    known_exposures: set[str] = frozenset(),
) -> dict[str, str]:
    """Classify every non-sentinel node in *workflow* as ``"agent"``, ``"source"``, ``"prompt"``,
    or ``"exposure"``.

    Call only after :func:`validate_workflow` has confirmed every node name resolves to
    exactly one of the catalogs — this function does not re-validate.
    """

    def _kind(name: str) -> str:
        if name in known_sources:
            return "source"
        if name in known_prompts:
            return "prompt"
        if name in known_exposures:
            return "exposure"
        return "agent"

    return {name: _kind(name) for name in workflow_agent_names(workflow)}


def resolve_workflow_entry_node(nodes: Sequence[str], node_kinds: dict[str, str]) -> str | None:
    """Return *workflow*'s first *agent*-kind node — the node whose ``approvals:``
    frontmatter configures the workflow's confirmation gate (same as a
    bare-agent dispatch), and the node whose checkpoint identity
    (``{thread_id}::{node}``, see :mod:`abt.core.orchestrator.workflow_executor.execute`)
    a pre-compile ``checkpoint.is_first_turn()`` peek checks (see
    :mod:`abt.checkpoint.execute_context`).

    Not literally ``nodes[0]``: a workflow commonly starts with a source/prompt/exposure
    node (e.g. fetching Slack thread context) before any agent runs, and treating that
    node as the entry would silently return no agent regardless of any agent's own
    frontmatter. Falls back to ``nodes[0]`` only when the workflow has no agent
    node at all.
    """
    return next((n for n in nodes if node_kinds.get(n) == "agent"), nodes[0] if nodes else None)


def _has_cycle(forward: dict[str, set[str]], nodes: set[str]) -> bool:
    WHITE, GRAY, BLACK = 0, 1, 2
    color = dict.fromkeys(nodes, WHITE)

    def visit(node: str) -> bool:
        color[node] = GRAY
        for nxt in forward.get(node, ()):
            if nxt not in color:  # START/END — not part of the cycle-budget subgraph
                continue
            if color[nxt] == GRAY:
                return True
            if color[nxt] == WHITE and visit(nxt):
                return True
        color[node] = BLACK
        return False

    return any(color[n] == WHITE and visit(n) for n in nodes)


def discover_workflows_dir(
    workflows_dir: Path,
    *,
    project_root: Path,
    project_name: str,
) -> dict[str, WorkflowResource]:
    """Scan ``workflows_dir/**/*.y(a)ml`` — one workflow per file, same convention as
    ``agents/``, ``sources/``, ``exposures/``, and ``triggers/``. Unlike those, the resource
    name defaults to the filename stem (overridable with an explicit ``name:`` key) rather
    than requiring the key outright — see :func:`raw_workflow_files`.
    """
    workflows: dict[str, WorkflowResource] = {}
    seen_paths: dict[str, Path] = {}
    for name, raw, path in raw_workflow_files(workflows_dir, project_root=project_root):
        if name in RESERVED_NODE_NAMES:
            raise ManifestError(
                f"Workflow name '{name}' collides with reserved workflow node names {sorted(RESERVED_NODE_NAMES)}",
                code="E_WORKFLOW_RESERVED_NAME",
            )
        if name in workflows:
            rel = path.relative_to(project_root)
            other_rel = seen_paths[name].relative_to(project_root)
            raise ManifestError(
                f"Duplicate workflow name {name!r}: {rel} and {other_rel}", code="E_WORKFLOW_DUPLICATE_NAME"
            )
        body = {k: v for k, v in raw.items() if k != "name"}
        workflows[name] = _build_workflow(
            name,
            body,
            project_name=project_name,
            source_path=str(path.relative_to(project_root)),
        )
        seen_paths[name] = path
    return workflows


def discover_workflows(
    project_root: Path,
    *,
    project_name: str,
    known_agents: set[str],
    known_sources: set[str] = frozenset(),
    known_prompts: set[str] = frozenset(),
    known_exposures: set[str] = frozenset(),
    workflows_dir: Path,
) -> dict[str, WorkflowResource]:
    """Load, desugar, and validate every workflow under *workflows_dir*."""
    workflows = discover_workflows_dir(workflows_dir, project_root=project_root, project_name=project_name)
    if not workflows:
        return {}

    if RESERVED_NODE_NAMES & known_agents:
        clashing = sorted(RESERVED_NODE_NAMES & known_agents)
        raise ManifestError(
            f"Agent name(s) {clashing} collide with reserved workflow node names {sorted(RESERVED_NODE_NAMES)}",
            code="E_WORKFLOW_RESERVED_NAME",
        )

    for workflow in workflows.values():
        validate_workflow(
            workflow,
            known_agents=known_agents,
            known_sources=known_sources,
            known_prompts=known_prompts,
            known_exposures=known_exposures,
        )

    return workflows
