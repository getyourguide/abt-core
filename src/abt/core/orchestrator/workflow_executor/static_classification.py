"""Static (compile-time-shaped) edge classification: cycle/back-edge analysis.

Answers *"can this edge's source ever fire without its target having fired first?"* — a structural
property of the graph, not of any particular run — once per graph build, rather than re-deriving
it per blocked node at runtime. This is what runtime rule 3 (see the package docstring) reduces to,
via :func:`~.state_machine._edge_blocks`. Nothing here needs a live ``_RunState``, which is what
makes it separable from ``state_machine.py`` — and potentially reusable by ``abt graph`` (topology
rendering) and ``abt doctor`` (static checks) without importing the runtime executor.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from abt.log import get_logger
from abt.workflows.schema import END, START

if TYPE_CHECKING:
    from abt.workflows import WorkflowResource

    from .graph import EdgeKey, _RtEdge

logger = get_logger(__name__)


def classify_workflow_edges(
    workflow: WorkflowResource,
) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
    """Return *workflow*'s ``(loop_back, recurrent_forward)`` edges as ``(source, target)`` pairs.

    The readable view of what :func:`classify_back_edges` / :func:`_recurrent_edges` decide, for
    tests and diagnostics: this classification is what rule 3 reduces to at runtime, so pinning it
    by name is how a graph shape's *intended* semantics get asserted directly rather than inferred
    from a node-visit census.

    Imports :func:`~.graph._build_graph` lazily — ``graph.py`` imports this module's
    :func:`classify_back_edges`/:func:`_recurrent_edges`/:func:`_forward_closure` at module level,
    so a top-level import here would be circular.
    """
    from .graph import _build_graph

    graph = _build_graph(workflow)

    def _pairs(keys: frozenset[EdgeKey]) -> frozenset[tuple[str, str]]:
        return frozenset(
            (graph.by_key[k].source, graph.by_key[k].target or "(respond)")
            for k in keys
            if graph.by_key[k].target != END
        )

    return _pairs(graph.back_edges), _pairs(graph.recurrent_edges)


def _forward_closure(
    outbound: dict[str, list[EdgeKey]],
    by_key: dict[EdgeKey, _RtEdge],
) -> dict[str, frozenset[str]]:
    """``node -> nodes reachable from it``, following **every** edge (loop-backs included).

    Purely structural (no run state), so it is computed once per graph build and shared by both
    halves of the classification: :func:`classify_back_edges` uses it to check that a node is
    genuinely *on* the cycle an edge would close, and :func:`_recurrent_edges` uses it to check
    whether an edge's source fires again on each turn. A self-loop makes its own node reachable
    from itself, which is the answer both callers want.
    """
    closure: dict[str, frozenset[str]] = {}
    sources = set(outbound) | {by_key[k].target for keys in outbound.values() for k in keys}
    for start in sources:
        if start is None or start in (START, END):
            continue
        seen: set[str] = set()
        frontier = [start]
        while frontier:
            current = frontier.pop()
            for key in outbound.get(current, ()):
                target = by_key[key].target
                if target is None or target in (START, END) or target in seen:
                    continue
                seen.add(target)
                frontier.append(target)
        closure[start] = frozenset(seen)
    return closure


def _fireable_nodes(
    nodes: tuple[str, ...],
    inbound: dict[str, list[EdgeKey]],
    by_key: dict[EdgeKey, _RtEdge],
    back_edges: set[EdgeKey],
) -> set[str]:
    """Nodes that can fire at all, given *back_edges* as the exempt (loop-back) set.

    Least fixed point over the static graph: a node fires once at least one inbound edge can
    deliver it work (sourced at ``START``, or at a node that itself can fire) and no *non-exempt*
    inbound edge is sourced at a node that cannot fire.
    """
    fireable: set[str] = set()
    while True:
        changed = False
        for node in nodes:
            if node in fireable:
                continue
            edges = inbound.get(node, [])
            if not edges:
                continue
            supplied = False
            blocked = False
            for key in edges:
                source = by_key[key].source
                if source == START or source in fireable:
                    supplied = True
                elif key not in back_edges:
                    blocked = True
                    break
            if supplied and not blocked:
                fireable.add(node)
                changed = True
        if not changed:
            return fireable


def classify_back_edges(
    nodes: tuple[str, ...],
    inbound: dict[str, list[EdgeKey]],
    by_key: dict[EdgeKey, _RtEdge],
    reachable: dict[str, frozenset[str]],
) -> frozenset[EdgeKey]:
    """Split a workflow's edges into loop-backs and genuine forward dependencies — statically.

    This answers the only question runtime rule 3 actually needs: *can this edge's source ever
    fire without its target having fired first?* No -> the edge is a **loop-back**, and waiting on
    it would deadlock. Yes -> it is a **forward dependency**, and the target must wait for it. That
    is a property of the graph, not of any particular run, so it is computed once here rather than
    re-derived per blocked node at runtime.

    Algorithm — minimal loop-back set by iterative exemption:

    1. Assume nothing is exempt and compute :func:`_fireable_nodes`.
    2. If every node can fire, done: no edge needs exempting, and no cycle is left unbroken
       (a node inside an unbroken cycle cannot be fireable).
    3. Otherwise take the first stuck node that is a genuine **cycle entry point**, which takes
       *two* conditions, both necessary:

       a. it has an *independent* way in — an inbound edge from ``START`` or from an
          already-fireable node — so it can be entered without the edge about to be exempted;
       b. for the specific edge being exempted, that edge's **source is reachable from the node
          itself** (forward walk over every edge, so a self-loop counts) — i.e. the node really
          does lie on the cycle that edge closes.

       Among all candidates satisfying (a)+(b) in this pass, condition (c) picks which one to
       exempt: **a conditional-group case beats a plain edge**; only if no conditional candidate
       exists (or several do) does declaration order decide.

       Exempt that edge as a loop-back and recompute. One edge per pass, so an exemption that
       unblocks other nodes is taken into account before any further exemption is considered.
    4. Stop when nothing is stuck, or when no exemption can make progress (impossible for a
       validated workflow, where every node is reachable from ``START``; if it somehow happens,
       the surviving edges stay forward and rule 6's ``E_WORKFLOW_DEADLOCK`` reports it loudly
       rather than this function guessing).

    **Why condition (b) is not redundant** (condition (a) alone is necessary but not sufficient): a
    node can have an independent inbound edge while
    being mere *downstream collateral* of an unrelated, unbroken cycle rather than a cycle entry
    point of its own. Two independent cycles feeding one shared sink
    (``[START,a1][a1,j1][j1,sink]``, ``[START,b1][b1,b2][b2,j2][j2,sink]``, ``j1 -> {a1, END}``,
    ``j2 -> {b1, END}``) is the minimal case: after ``j1 -> a1`` is exempted, ``sink`` is stuck on
    ``j2 -> sink`` yet has ``j1 -> sink`` from a fireable source, so condition (a) accepted it and
    ``j2 -> sink`` — a genuine forward dependency — was exempted as a third "loop-back". ``sink``
    then fired **twice**, once per cycle, instead of once with both ``j1`` and ``j2`` in context:
    a silent wrong answer with ``ok=True``. Condition (b) rejects it, because ``j2`` is not
    reachable from ``sink`` (``sink`` only reaches ``END``), so the pass moves on to ``b1`` — which
    *does* reach ``j2`` — and the minimal two-edge set falls out. This was also declaration-order
    dependent (declaring ``[j1,sink]``/``[j2,sink]`` after ``[b2,j2]`` happened to give the right
    answer), and unlike the genuinely ambiguous cycle in the tie-break note below, this shape has
    exactly one minimal exempt set — so order was picking a *wrong* answer, not one of several
    defensible ones.

    **Why condition (c) exists**: (a)+(b) can leave *two* candidates in the same pass that are
    structurally indistinguishable — same minimal cardinality, both on the cycle, both independently
    entered — with only one of them correct. On the two-entry shape
    (``[START,h][h,c1][c1,c2][c2,j][h,j]`` with ``j -> {again: c1, default: END}``), both ``c1``
    (exempting the conditional ``j -> c1``) and ``j`` (exempting the plain ``c2 -> j``) qualify.
    Declaration order alone gets this right only because ``c1`` happens to be declared before ``j``;
    re-declaring the identical graph with ``j`` first exempts ``c2 -> j`` and ``j`` fires on ``h``
    alone (the premature-fire defect). ADV12 is the mirror of this case. The tie is broken by *what
    the author wrote*: a loop-back can only ever be expressed as a conditional case, so when a conditional candidate and
    a plain candidate are otherwise equal, the conditional one is the loop-back and the plain one is
    a dependency. Both shapes now classify identically under every declaration order.

    **Why not DFS back-edge classification** (the textbook approach, and the first thing tried):
    DFS labels an edge a back edge when its target is on the current DFS stack, which makes the
    answer depend on DFS discovery order — and for two loop-backs sharing one join
    (``[START,u][START,v][u,join][v,join]`` with ``join -> {u, END}`` / ``join -> {v, END}``) DFS
    reaches ``v`` *through* ``join``, so it labels ``v -> join`` — a genuine forward dependency —
    as the back edge, and ``join`` then fires on ``u`` alone without ever waiting for ``v``.
    BFS-level classification (``level(target) <= level(source)``) fails the mirror case: in
    ``[START,h][h,c1][c1,c2][c2,j][h,j]`` the skip-level edge ``h -> j`` puts ``j`` at level 2 and
    ``c2`` at level 3, so the genuine dependency ``c2 -> j`` would be labelled a back edge. Both
    are order/shape artefacts; the fixed point above is defined by what the edges *mean*, so it
    holds on every shape in the adversarial set (see the tests).
    """
    back: set[EdgeKey] = set()
    while True:
        fireable = _fireable_nodes(nodes, inbound, by_key, back)
        stuck = [n for n in nodes if n not in fireable]
        if not stuck:
            return frozenset(back)
        # Every exemption this pass could legitimately make, in declaration order (stuck nodes in
        # node-declaration order, then each node's inbound edges in theirs).
        candidates: list[EdgeKey] = []
        for node in stuck:
            edges = inbound.get(node, [])
            # (a) can this node be entered at all without the edge we are about to exempt?
            has_independent_entry = any(by_key[k].source == START or by_key[k].source in fireable for k in edges)
            if not has_independent_entry:
                continue
            on_cycle_with = reachable.get(node, frozenset())
            for key in edges:
                source = by_key[key].source
                if key in back or source == START or source in fireable:
                    continue
                # (b) …and does this node actually lie on the cycle this edge would close?
                if source not in on_cycle_with:
                    continue
                candidates.append(key)
        # (c) Prefer a conditional-group case over a plain edge. In this design a loop-back can
        # *only* be authored as a conditional case — there is no other way to say "sometimes go
        # back, otherwise exit" — while a plain `[a, b]` edge is always an unconditional declared
        # dependency, so a plain edge can never legitimately be the thing exempted as a loop-back.
        # This comes straight from the IR (``group is not None`` ⇔ the edge is a ``cases:``/
        # ``conditions:``/``default:`` target), not from another heuristic over the fixed point.
        chosen = next((k for k in candidates if by_key[k].group is not None), None)
        if chosen is None:
            # No conditional candidate: fall back to declaration order, as before. A tie between
            # two *conditional* candidates also lands here (below), and that residual case is a
            # genuinely ambiguous authoring choice, not a defect — see the tie-break note above.
            chosen = candidates[0] if candidates else None
        exempted = chosen is not None
        if chosen is not None:
            back.add(chosen)
        if not exempted:
            logger.warning(
                "Workflow graph: %d node(s) %s cannot be shown to fire; leaving their inbound "
                "edges as forward dependencies.",
                len(stuck),
                sorted(stuck),
            )
            return frozenset(back)


def _recurrent_edges(
    nodes: tuple[str, ...],
    inbound: dict[str, list[EdgeKey]],
    by_key: dict[EdgeKey, _RtEdge],
    back_edges: frozenset[EdgeKey],
    reachable: dict[str, frozenset[str]],
) -> frozenset[EdgeKey]:
    """Forward edges whose source can fire *again* after their target fires.

    Structurally: ``source`` is reachable from ``target`` (following every edge, loop-backs
    included — :func:`_forward_closure`). Those are the edges that carry a fresh value on each turn
    of a cycle, so a consumed one must be re-supplied before its target may re-run. A consumed
    forward edge that is **not** recurrent — a ``START``-fed input, or a branch that hangs off a
    node outside the cycle — can never deliver again, so it must not block re-entry (that is rule
    7's "inbound edge state is cleared", made precise).

    Note this is *structural* recurrence only. Whether a recurrent edge will actually refresh on
    the current turn is a run-state question, answered separately in
    :func:`~.state_machine._edge_blocks`.
    """
    recurrent: set[EdgeKey] = set()
    for node in nodes:
        reachable_from_node = reachable.get(node, frozenset())
        for key in inbound.get(node, ()):
            if key in back_edges:
                continue
            if by_key[key].source in reachable_from_node:
                recurrent.add(key)
    return frozenset(recurrent)
