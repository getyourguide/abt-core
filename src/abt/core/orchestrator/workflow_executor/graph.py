"""Pure graph construction from a compiled ``workflows/*.yaml`` workflow.

No run state, no I/O: turns :class:`~abt.workflows.WorkflowResource` edges into the adjacency
view (:class:`_Graph`) the rest of the package walks. Split out of the former
``workflow_executor.py`` alongside ``static_classification.py`` so "what is true about the
graph" stays separable from "what happens when we run it" (``state_machine.py``/``execute.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from abt.workflows.schema import END, START, ConditionalEdge, PlainEdge

from .static_classification import _forward_closure, _recurrent_edges, classify_back_edges

if TYPE_CHECKING:
    from abt.workflows import WorkflowResource
    from abt.workflows.schema import Edge

#: Slot number reserved for a conditional group's ``default:`` target.
_DEFAULT_SLOT = -1

#: ``pending`` never activated · ``completed`` activated, not yet consumed · ``dead`` killed by a
#: branch decision or dead-propagation · ``spent`` was completed and has been consumed by an
#: execution of its target (distinct from ``pending``: a spent edge has already delivered once,
#: which is what lets a node re-enter a cycle without waiting on inputs that can never re-fire).
EdgeState = Literal["pending", "completed", "dead", "spent"]

#: ``(edge index in workflow.edges, slot within a conditional group)``.
EdgeKey = tuple[int, int]


@dataclass(frozen=True, slots=True)
class _RtEdge:
    """One *runtime* edge: a plain edge, or a single case/default of a conditional group.

    A conditional group in the IR is one :class:`~abt.workflows.schema.ConditionalEdge`; the
    activation model needs each of its cases to be an independently activatable/killable edge
    (rule 2, see the package docstring), so each case and the group's ``default:`` becomes its own
    ``_RtEdge`` sharing a ``group``.
    """

    key: EdgeKey
    source: str
    #: Agent name, ``END``, or ``None`` for a ``{respond: ...}`` literal terminal.
    target: str | None
    #: Literal text for a ``{respond: ...}`` terminal (mutually exclusive with a real target).
    response: str | None
    #: Index into ``workflow.edges`` of the owning conditional group, or ``None`` when plain.
    group: int | None


@dataclass(frozen=True, slots=True)
class _Graph:
    """Adjacency view of one workflow's runtime edges."""

    by_key: dict[EdgeKey, _RtEdge]
    inbound: dict[str, list[EdgeKey]]
    outbound: dict[str, list[EdgeKey]]
    #: Real agent nodes in declaration order (``START``/``END``/literals excluded).
    nodes: tuple[str, ...]
    #: Conditional groups by ``workflow.edges`` index, for condition evaluation.
    groups: dict[int, ConditionalEdge]
    #: Loop-back edges (:func:`~.static_classification.classify_back_edges`) — structural,
    #: computed once, never block.
    back_edges: frozenset[EdgeKey]
    #: Forward edges whose source is reachable *from* their target, i.e. the source fires again on
    #: each turn of a cycle, so a consumed one must be re-supplied before the target re-runs.
    recurrent_edges: frozenset[EdgeKey]


def _iter_runtime_edges(edges: tuple[Edge, ...]) -> list[_RtEdge]:
    out: list[_RtEdge] = []
    for i, edge in enumerate(edges):
        if isinstance(edge, PlainEdge):
            out.append(_RtEdge(key=(i, 0), source=edge.source, target=edge.target, response=None, group=None))
            continue
        for slot, case in enumerate(edge.conditions):
            out.append(
                _RtEdge(
                    key=(i, slot),
                    source=edge.source,
                    target=case.target.agent,
                    response=case.target.response,
                    group=i,
                )
            )
        out.append(
            _RtEdge(
                key=(i, _DEFAULT_SLOT),
                source=edge.source,
                target=edge.default.agent,
                response=edge.default.response,
                group=i,
            )
        )
    return out


def _build_graph(workflow: WorkflowResource) -> _Graph:
    rt_edges = _iter_runtime_edges(workflow.edges)
    by_key = {e.key: e for e in rt_edges}
    inbound: dict[str, list[EdgeKey]] = {}
    outbound: dict[str, list[EdgeKey]] = {}
    order: list[str] = []

    def _note(name: str) -> None:
        if name not in (START, END) and name not in order:
            order.append(name)

    for e in rt_edges:
        outbound.setdefault(e.source, []).append(e.key)
        _note(e.source)
        if e.target is not None:
            inbound.setdefault(e.target, []).append(e.key)
            _note(e.target)

    groups = {i: edge for i, edge in enumerate(workflow.edges) if isinstance(edge, ConditionalEdge)}
    nodes = tuple(order)
    reachable = _forward_closure(outbound, by_key)
    back_edges = classify_back_edges(nodes, inbound, by_key, reachable)
    return _Graph(
        by_key=by_key,
        inbound=inbound,
        outbound=outbound,
        nodes=nodes,
        groups=groups,
        back_edges=back_edges,
        recurrent_edges=_recurrent_edges(nodes, inbound, by_key, back_edges, reachable),
    )


def workflow_node_names(workflow: WorkflowResource) -> tuple[str, ...]:
    """Every real agent node in *workflow*, in declaration order.

    Used by the dispatch layer to scope compile/validation (e.g. ``--mock-source`` checks)
    to the agents this workflow can actually run.
    """
    return _build_graph(workflow).nodes


def downstream_agent_nodes(workflow: WorkflowResource, *, node_kinds: Mapping[str, str]) -> frozenset[str]:
    """Agent nodes that can only run after another agent has: the later stages of the workflow.

    Reachability follows every forward edge, through sources, prompts and exposures alike, and ignores
    loop-backs so the head of a cycle stays a first stage. It is structural (no run state), so the answer
    is the same on every iteration and for every branch a condition might pick.
    """
    graph = _build_graph(workflow)
    forward: dict[str, list[str]] = {}
    for key, edge in graph.by_key.items():
        if key not in graph.back_edges and edge.target not in (None, END):
            forward.setdefault(edge.source, []).append(edge.target)
    reached: set[str] = set()
    frontier = [node for node in graph.nodes if node_kinds.get(node) == "agent"]
    while frontier:
        for target in forward.get(frontier.pop(), ()):
            if target not in reached:
                reached.add(target)
                frontier.append(target)
    return frozenset(node for node in reached if node_kinds.get(node) == "agent")
