"""The live execution-state machine: the fixed-point runtime loop the package docstring describes.

Isolating it means the 9-point semantic contract (see the package docstring's "Workflow execution
semantics (normative)" list) gets targeted unit tests against the state machine alone, without
spinning up real agent execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from abt.contracts.types import RunResult
from abt.infra.debug_log import log_debug_event
from abt.log import get_logger
from abt.runtime.routing_common import evaluate_conditions
from abt.workflows.schema import END, START

from .graph import _DEFAULT_SLOT, EdgeKey, EdgeState, _Graph

if TYPE_CHECKING:
    from abt.workflows.schema import ConditionalEdge

logger = get_logger(__name__)


@dataclass(slots=True)
class _NodeInvocation:
    """One scheduled node execution and the predecessor outputs it consumes."""

    node: str
    predecessors: tuple[str, ...]
    iteration: int


@dataclass(slots=True)
class _RunState:
    """Mutable execution state for one workflow run."""

    edge_state: dict[EdgeKey, EdgeState]
    counts: dict[str, int]
    results: dict[str, RunResult] = field(default_factory=dict)
    #: Every node result in execution order (a node appears once per execution).
    history: list[RunResult] = field(default_factory=list)
    #: Result carried by the most recent path that reached a terminal (``END`` or a
    #: ``{respond: ...}`` literal), if any.
    terminal: RunResult | None = None
    #: The node result :attr:`terminal` was derived from — kept so a ``respond:`` literal
    #: (which rewrites the text into a copy) doesn't get its source node counted twice.
    terminal_source: RunResult | None = None
    #: ``{respond: ...}`` literals emitted, in order.
    response_terminals: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _SlottedCase:
    """``RouteCondition``-shaped view of one conditional case, tagged with its slot.

    :func:`evaluate_conditions` (rule 9's first-match-wins walk, reused verbatim rather than
    re-implemented) reads only ``field``/``op``/``value`` and returns either one of the inputs
    or the fallback it was given — carrying the slot on the object is what lets us map its
    return value back to a runtime edge without an identity scan.
    """

    field: str | None
    op: str | None
    value: Any
    slot: int


def _select_slot(group: ConditionalEdge, structured: dict[str, Any] | None) -> int:
    """Return the winning slot of *group* — rule 9 (first match wins), else the default slot."""
    cases = [_SlottedCase(field=c.field, op=c.op, value=c.value, slot=i) for i, c in enumerate(group.conditions)]
    fallback = _SlottedCase(field=None, op=None, value=None, slot=_DEFAULT_SLOT)
    winner = evaluate_conditions(cast("Any", cases), cast("Any", fallback), structured or {})
    return cast("_SlottedCase", winner).slot


def _activate_outbound(graph: _Graph, state: _RunState, node: str, result: RunResult | None) -> None:
    """Rule 2: activate *node*'s plain edges and exactly one case per conditional group."""
    handled_groups: set[int] = set()
    for key in graph.outbound.get(node, ()):
        edge = graph.by_key[key]
        if edge.group is None:
            state.edge_state[key] = "completed"
            continue
        if edge.group in handled_groups:
            continue
        handled_groups.add(edge.group)
        group = graph.groups[edge.group]
        structured = result.structured if result is not None else None
        if structured is not None and not isinstance(structured, dict):
            logger.warning(
                "Workflow node %r produced non-mapping structured output (%s) — conditional edge "
                "falls back to 'default:'.",
                node,
                type(structured).__name__,
            )
            structured = None
        if structured is None and result is not None:
            logger.warning(
                "Workflow node %r produced no structured output (ok=%s, warning=%r) — conditional "
                "edge falls back to 'default:'.",
                node,
                result.ok,
                result.warning,
            )
        winning_slot = _select_slot(group, structured)
        for sibling_key in graph.outbound[node]:
            sibling = graph.by_key[sibling_key]
            if sibling.group != edge.group:
                continue
            if sibling.key[1] == winning_slot:
                state.edge_state[sibling_key] = "completed"
            else:
                state.edge_state[sibling_key] = "dead"
        winner = graph.by_key[(edge.group, winning_slot)]
        log_debug_event(
            "[WORKFLOW]",
            "conditional",
            node=node,
            slot="default" if winning_slot == _DEFAULT_SLOT else winning_slot,
            target=winner.target or "(respond)",
        )
        if winner.target is None and winner.response is None:
            # Rule 10 says this is structurally impossible (validation requires a default with a
            # target); degrade to "this path ends here" rather than crashing if it ever happens.
            logger.warning(
                "Workflow node %r: conditional edge resolved to a target with neither an agent nor "
                "a response — ending this path.",
                node,
            )


def _record_terminals(graph: _Graph, state: _RunState, node: str, result: RunResult) -> None:
    """Note ``END`` arrivals and ``{respond: ...}`` literals produced by *node*'s activation."""
    for key in graph.outbound.get(node, ()):
        if state.edge_state[key] != "completed":
            continue
        edge = graph.by_key[key]
        if edge.target == END:
            state.terminal = result
            state.terminal_source = result
        elif edge.target is None and edge.response is not None:
            state.response_terminals.append(edge.response)
            state.terminal = replace(result, text=edge.response, structured=None)
            state.terminal_source = result


def _propagate_dead(graph: _Graph, state: _RunState) -> None:
    """Rule 4: a node that can no longer be entered is dead, and its outbound edges die too.

    "Can no longer be entered" is judged on **forward** inbound edges only: by construction every
    node is reachable from ``START`` along forward edges (that is what
    :func:`~.static_classification.classify_back_edges` guarantees), so once all of them are dead
    nothing can ever deliver work here — a pending loop-back cannot, since its own source is
    downstream of this node. Judging it on *all* inbound edges would leave a cycle whose only entry
    branch went dead looking merely stalled, which rule 6 would then (wrongly) report as a
    deadlock.
    """
    while True:
        changed = False
        for node in graph.nodes:
            forward = [k for k in graph.inbound.get(node, []) if k not in graph.back_edges]
            if not forward or any(state.edge_state[k] != "dead" for k in forward):
                continue
            for key in graph.outbound.get(node, ()):
                if state.edge_state[key] == "pending":
                    state.edge_state[key] = "dead"
                    changed = True
        if not changed:
            return


def _deliverable_nodes(graph: _Graph, state: _RunState) -> frozenset[str]:
    """Nodes that can still fire before this run ends, judged from *current* run state.

    A node can still fire if it is about to (it holds a ``completed`` inbound edge) or if it is
    reachable, forward along not-yet-``dead`` edges, from such a node. Everything else is
    unreachable for the remainder of the run: no activation can ever get there, because
    activations only ever travel forward along non-dead edges out of nodes that hold completed
    inbound edges.

    Used by :func:`_edge_blocks` for exactly one decision — whether a ``spent`` *recurrent* edge
    still blocks — and deliberately not for anything else. See that function for why an
    over-approximation here is safe.
    """
    seeds = [
        node for node in graph.nodes if any(state.edge_state[k] == "completed" for k in graph.inbound.get(node, ()))
    ]
    seen = set(seeds)
    frontier = list(seeds)
    while frontier:
        current = frontier.pop()
        for key in graph.outbound.get(current, ()):
            if state.edge_state[key] == "dead":
                continue
            target = graph.by_key[key].target
            if target is None or target in (START, END) or target in seen:
                continue
            seen.add(target)
            frontier.append(target)
    return frozenset(seen)


def _edge_blocks(graph: _Graph, state: _RunState, key: EdgeKey, deliverable: frozenset[str]) -> bool:
    """Does inbound edge *key* keep its target from being runnable right now?

    Rule 3, and the whole of it — the *structural* half needs no per-node search, because
    :func:`~.static_classification.classify_back_edges` answered it once:

    * a **loop-back** edge never blocks (its source is downstream of this node, so waiting on it
      is a guaranteed deadlock — rule 7 handles it once the source does fire);
    * a **forward** edge blocks until it is ``completed`` or ``dead``;
    * a forward edge already consumed by an earlier execution of this node (``spent``) never
      blocks again unless it is *recurrent* — a spent non-recurrent edge (a ``START``-fed input,
      or a branch hanging off a node outside the cycle) can never deliver again, so continuing to
      wait on it would deadlock every cycle re-entry.

    The one part that is **not** structural: a spent *recurrent* edge blocks
    only while its source can still deliver **on this turn** — i.e. its source is in
    *deliverable* (:func:`_deliverable_nodes`). "This edge refreshes on every turn of the cycle"
    is a whole-graph property; "will it refresh *this* turn" depends on which conditional case
    actually fired, which no static classification can know. Treating recurrence alone as
    permanently blocking silently stalled two legal shapes:

    * two independent loop-backs out of one join whose conditions resolve *differently*
      (``again_u=True, again_v=False``): ``v``'s loop-back dies, ``v`` can never fire again, and
      ``join`` waited forever on ``v -> join`` while ``u -> join`` kept arriving;
    * nested cycles (a loop inside a loop): the inner loop's body has a recurrent input from the
      *outer* loop's body, which cannot be re-supplied on a turn where the outer loop-back did
      not fire — so the inner loop was dead on arrival.

    Why reintroducing a reachability-shaped check here is safe, where an OR-shaped reachability
    check is unsound: used to decide whether a node could run *at all*, a wrong answer fires a
    node early, on partial context. This check
    only ever *unblocks* a node that is already stalled on a spent recurrent edge; it can never
    let a node overtake a dependency that can still arrive (if the source can still fire, it is
    forward-reachable from whatever is currently completed, so it is in *deliverable* and still
    blocks). A wrong answer here costs an extra stall — which rule 6's hardened
    ``E_WORKFLOW_DEADLOCK`` guard reports loudly — never a premature, wrong-context execution.
    """
    if key in graph.back_edges:
        return False
    edge_state = state.edge_state[key]
    if edge_state in ("completed", "dead"):
        return False
    if edge_state == "spent":
        return key in graph.recurrent_edges and graph.by_key[key].source in deliverable
    return True  # pending: never activated


def _ready_nodes(graph: _Graph, state: _RunState) -> list[str]:
    """Rule 3: no inbound edge still blocking, and at least one carrying a fresh value."""
    deliverable = _deliverable_nodes(graph, state)
    ready: list[str] = []
    for node in graph.nodes:
        inbound = graph.inbound.get(node, [])
        if not inbound:
            continue
        if not any(state.edge_state[k] == "completed" for k in inbound):
            continue
        if any(_edge_blocks(graph, state, k, deliverable) for k in inbound):
            continue
        ready.append(node)
    return ready


def _stalled_nodes(graph: _Graph, state: _RunState) -> list[str]:
    """Rule 6's deadlock discriminator: what does an exhausted frontier leave outstanding?

    Two kinds of node qualify, and each is an unambiguous stall:

    1. a node holding an **unconsumed ``completed`` inbound edge** that is nonetheless not
       runnable — something was handed to it and it never ran. A finished run has consumed every
       activation it produced, so this is impossible in a healthy run regardless of shape, which
       makes it the cheapest possible net for a rule-3 bug;
    2. a node that **never executed and is not dead**. A node legitimately skipped by a branch
       decision ends up with every *forward* inbound edge ``dead`` (rule 4 propagates
       transitively), so anything left over means the walk stopped with work structurally
       outstanding.

    Either way: ``E_WORKFLOW_DEADLOCK``, never a quietly-partial ``ok=True``.
    """
    stalled: list[str] = []
    for node in graph.nodes:
        inbound = graph.inbound.get(node, [])
        if any(state.edge_state[k] == "completed" for k in inbound):
            stalled.append(node)
            continue
        if state.counts[node]:
            continue
        forward = [k for k in inbound if k not in graph.back_edges]
        if forward and all(state.edge_state[k] == "dead" for k in forward):
            continue
        stalled.append(node)
    return stalled


def _consume_inbound(graph: _Graph, state: _RunState, node: str) -> tuple[str, ...]:
    """Return *node*'s completed predecessors, then mark those edges ``spent`` (rule 7).

    Consuming is what "its inbound edge state is cleared so it can become runnable again" means in
    practice. ``spent`` rather than back to ``pending``, so :func:`_edge_blocks` can tell "this
    input already delivered and cannot deliver again" (must not block re-entry) from "this input
    has never delivered" (must block).
    """
    predecessors = [graph.by_key[k].source for k in graph.inbound.get(node, ()) if state.edge_state[k] == "completed"]
    for key in graph.inbound.get(node, ()):
        if state.edge_state[key] == "completed":
            state.edge_state[key] = "spent"
    # Declaration order, deduped (a diamond can hand the same predecessor twice).
    return tuple(dict.fromkeys(p for p in predecessors if p != START))
