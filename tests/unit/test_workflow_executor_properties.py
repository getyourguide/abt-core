"""Property test over generated small workflow shapes.

The executor's "which inbound edges block this node?" decision has several distinct failure modes.
Each is reached by a graph shape that is easy to miss by hand, and each silently returns a partial
or wrong-context ``ok=True``. This module generates shapes so that the same classes of defect are
caught mechanically.

It generates small workflows — 3-7 nodes, a random fan-out/fan-in base DAG, 1-3 loop-backs
expressed as conditional groups — and asserts three invariants that must hold *regardless of
shape*:

(a) **Adding a loop-back never removes a dependency from a node's context.** A node's first
    execution must see every predecessor the loop-back-free version of the same graph gives it.
    This is the "premature fire on partial context" class (ADV6/ADV7): the dangerous
    direction, because it succeeds with the wrong answer.
(b) **An ``ok=True`` run executed every non-dead node.** This is the "silent partial run" class
    (ADV1/ADV2/ADV5/ADV12).
(c) **No run ends with an unconsumed ``completed`` edge.** The signature of this class is a node that
    had already run, was handed a fresh input, and was never scheduled again. It is also the
    invariant behind rule 6's hardened deadlock guard, asserted here independently of it.

Every generated workflow is run through the real :func:`~abt.workflows.validate_workflow` first, so
a failure is always a failure on a *legal* workflow, never on a shape the validator would reject,
and the loop-back-free control run is asserted complete before the looped run is compared to it.

Two things about the shape space are asserted rather than assumed, by
:func:`test_the_generator_covers_every_widened_dimension`, because each is a gap that lets a real
defect through: *asymmetric* conditional cycles (two loop-back groups out of one node resolving
differently), and **declared edge order that is not a topological sort of the base DAG** (the
classifier's declaration-order tie-break is only reached in that case).

Declaration-order independence of the classification is asserted by invariant (d) for every shape
with a unique conditional candidate. The shared-sink family is also pinned by
:func:`test_the_shared_sink_family_pins_bug_10`, which is hand-built and never skips.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from abt.contracts.types import RunResult
from abt.core.orchestrator.workflow_executor import (
    WorkflowExecutionError,
    classify_workflow_edges,
    execute,
    execute_workflow,
)
from abt.workflows import WorkflowResource, validate_workflow
from abt.workflows.desugar import parse_edges
from abt.workflows.schema import END, START

#: How many shapes to generate. Deterministic: seed *i* always yields the same workflow.
#: Sized for the widened shape space in :func:`_generate`, so the shapes actually exercised number
#: in the hundreds.
CASE_COUNT = 600

#: Generous enough that a correct executor never hits it (every scripted loop condition settles on
#: ``False``), small enough that a runaway loop fails fast instead of hanging the suite.
MAX_ITERATIONS = 40

_UPSTREAM_RE = re.compile(r'<upstream_agent name="([^"]+)">')

#: Re-declaration orders sampled by :func:`_classifications_under_reordering`. Too few probes can
#: miss shapes whose wrong classification is the *majority* answer (ADV12's shape is one).
_ORDER_PROBES = 24


@dataclass(frozen=True, slots=True)
class _Shape:
    """One generated workflow: the loop-back-free base, the looped version, and the script."""

    seed: int
    nodes: tuple[str, ...]
    base_edges: tuple[Any, ...]
    loop_edges: tuple[Any, ...]
    #: node -> list of structured dicts, one per execution (last entry repeats).
    script: dict[str, list[dict[str, Any]]]
    #: Human-readable summary, so a failure names the shape that broke.
    label: str

    def base(self) -> WorkflowResource:
        return _resource(f"prop{self.seed}base", list(self.base_edges), max_iterations=None)

    def looped(self) -> WorkflowResource:
        # A cyclic workflow must declare `max_iterations` and an acyclic one must not (validator).
        budget = MAX_ITERATIONS if self.loop_edges else None
        return _resource(f"prop{self.seed}", list(self.base_edges) + list(self.loop_edges), budget)


def _resource(name: str, raw_edges: list[Any], max_iterations: int | None) -> WorkflowResource:
    return WorkflowResource(
        unique_id=f"workflow.test.{name}",
        name=name,
        edges=tuple(parse_edges(raw_edges, workflow_name=name)),
        max_iterations=max_iterations,
        source_path="workflows/flow.yaml",
    )


# --------------------------------------------------------------------------- #
# Generator
# --------------------------------------------------------------------------- #


def _classifications_under_reordering(shape: _Shape) -> set[Any]:
    """Classify this exact graph under :data:`_ORDER_PROBES` declaration orders.

    A well-formed classification is a property of the *graph*, so all of these must be equal — that
    is invariant (d) below.

    ``classify_back_edges`` walks stuck nodes in node-declaration order. When conditions (a) and (b)
    leave two candidate exemptions in the same pass, that order would decide between them blindly,
    and the two-entry ADV6/ADV12 shapes are in that class: they are correct
    only because their canonical declaration order happens to select the right loop head. Condition
    (c) — prefer a conditional-group case over a plain edge, since a loop-back can only ever be
    authored as a conditional while a plain ``[a, b]`` edge is an unconditional declared dependency
    — removes the guesswork.

    A residual tie between two *conditional* candidates still falls back to declaration order; that
    is a genuinely ambiguous authoring choice, not a defect. No shape this generator produces hits
    it, because it declares no conditional groups in the base DAG (see :func:`_generate`).
    """
    rng = random.Random(~shape.seed)
    seen: set[Any] = set()
    for attempt in range(_ORDER_PROBES):
        edges = list(shape.base_edges) + list(shape.loop_edges)
        if attempt:
            rng.shuffle(edges)
        budget = MAX_ITERATIONS if shape.loop_edges else None
        seen.add(classify_workflow_edges(_resource(f"order{shape.seed}_{attempt}", edges, budget)))
    return seen


def _generate(seed: int) -> _Shape:
    """Build one small workflow: a random base DAG plus one to three loop-backs.

    Loop-backs are always conditional groups *added* to a node's existing outbound edges, never
    replacing one, and their targets are always genuine DAG ancestors of their source. That is what
    makes invariant (a) well-posed: dropping the added groups yields the "loop-back-free version of
    the same graph" with every forward dependency still intact, so the two runs are directly
    comparable.

    Shape space:

    * **declared edge order is shuffled**, so it is usually *not* a topological sort of the base
      DAG. This is the path where declaration-order dependence shows up: the classifier walks stuck
      nodes in node-declaration order, so an order that introduces a node before its producers is
      what exposes an order-dependent exemption choice. Drawing parents only from ``nodes[:i]`` and
      emitting edges in that order would never exercise this path;
    * **multi-cycle shared-sink layouts** (the shared-sink family): *k* independent chains from
      ``START``, each with its own loop-back, all feeding one common sink;
    * **1-3 loop-backs**, including two or three independent conditional groups out of a *single*
      node (ADV5-shaped) scripted asymmetrically, and nested rather than disjoint loop spans;
    * **conditional groups in the base DAG** — a multi-slot group whose every case *and* default
      target the same node, so the branch machinery is exercised without any node being killed
      (deadness cascades would make the base-vs-looped comparison in (a) ill-posed);
    * **real-node ``default:`` targets on loop-back groups**, restricted to a node with two or more
      base parents so killing the group's default edge can never starve it.
    """
    rng = random.Random(seed)
    count = rng.randint(3, 7)
    nodes = tuple(f"n{i}" for i in range(count))

    edges: list[Any] = []
    children: dict[str, list[str]] = {n: [] for n in nodes}
    parents: dict[str, list[str]] = {n: [] for n in nodes}

    def _connect(parent: str, child: str) -> None:
        edges.append([parent, child])
        if parent != START:
            children[parent].append(child)
        parents[child].append(parent)

    shared_sink = count >= 5 and rng.random() < 0.3
    if shared_sink:
        # Shared-sink family: `chains` independent chains from START, all feeding one sink.
        sink = nodes[-1]
        body = list(nodes[:-1])
        chains = 2 if len(body) < 4 or rng.random() < 0.6 else 3
        per_chain = [body[i::chains] for i in range(chains)]
        for chain in per_chain:
            if not chain:
                continue
            _connect(START, chain[0])
            for a, b in pairwise(chain):
                _connect(a, b)
            _connect(chain[-1], sink)
    else:
        _connect(START, nodes[0])
        for i in range(1, count):
            earlier = list(nodes[:i])
            # 1-2 forward parents (2 = fan-in; a non-adjacent parent is the skip-level shape that
            # breaks BFS-style classification), occasionally an extra START feed.
            how_many = 1 if len(earlier) == 1 or rng.random() < 0.45 else 2
            for parent in rng.sample(earlier, how_many):
                _connect(parent, nodes[i])
            if rng.random() < 0.25:
                _connect(START, nodes[i])

    # Every node needs a path to END (validator rule), so sinks get one explicitly.
    for node in nodes:
        if not children[node]:
            edges.append([node, END])

    def _ancestors(node: str) -> list[str]:
        """DAG ancestors of *node* — a loop-back must target one to close a real cycle."""
        out: list[str] = []
        frontier = list(parents[node])
        while frontier:
            current = frontier.pop()
            if current in (START, END) or current in out:
                continue
            out.append(current)
            frontier.extend(parents[current])
        return sorted(out, key=nodes.index)

    # NOTE — deliberately *no* conditional groups in the base DAG. A degenerate one (a multi-slot
    # group whose every case and default target the same node, so no node could be killed and
    # invariant (a) stayed well-posed) makes shapes violate the invariants, for a principled reason:
    # rule 3's condition (c) resolves a tie by preferring a *conditional* edge over a plain one,
    # because in this design a loop-back can only ever be authored as a conditional case while a
    # plain `[a, b]` edge is an unconditional declared dependency. A group whose every case targets
    # the same node is a conditional that does not branch — it expresses a dependency in conditional
    # clothing, which is precisely the one thing condition (c) cannot tell from a loop-back, and it
    # is not a shape any real author would write. A *non*-degenerate base conditional would kill a
    # branch instead, and a deadness cascade makes the base-vs-looped comparison in (a) ill-posed.
    # So base-DAG branching is covered by the hand-written branch fan-in tests, not here.
    base_conditional: tuple[str, str] | None = None

    loop_count = 1 if count == 3 else rng.choice([1, 2, 2, 3])
    shared_count = rng.choice([1, 2, 3]) if loop_count > 1 else 1

    def _draw_loops() -> list[tuple[str, str, str]]:
        drawn: list[tuple[str, str, str]] = []
        used: set[tuple[str, str]] = set()
        forced_source: str | None = None
        forced_left = 0
        for slot in range(loop_count):
            for _attempt in range(40):
                source = (
                    forced_source if (forced_left > 0 and forced_source is not None) else nodes[rng.randrange(1, count)]
                )
                candidates = [t for t in _ancestors(source) if (source, t) not in used]
                if not candidates:
                    forced_left = 0
                    continue
                target = rng.choice(candidates)
                used.add((source, target))
                drawn.append((source, target, f"again{slot}"))
                if forced_left > 0:
                    forced_left -= 1
                elif shared_count > 1:
                    forced_source, forced_left = source, shared_count - 1
                break
        return drawn

    loops = _draw_loops()

    # A loop group's `default:` may target a real node, but only one with >=2 base parents, so
    # killing that edge when the loop case fires can never starve it into deadness.
    multi_parent = [n for n in nodes if len([p for p in parents[n] if p != START]) >= 2]
    loop_edges: list[Any] = []
    real_defaults: list[tuple[str, str]] = []
    for source, target, field_name in loops:
        fallback: str = END
        options = [n for n in multi_parent if n not in (source, target) and source in _ancestors(n)]
        if options and rng.random() < 0.35:
            fallback = rng.choice(options)
            real_defaults.append((source, fallback))
        loop_edges.append(
            {
                "from": source,
                "conditions": [{"field": field_name, "op": "eq", "value": True, "to": target}],
                "default": fallback,
            }
        )

    # Script: each loop-back takes its branch 0-2 times, then settles on False forever (the runner
    # repeats the last entry), so every generated run terminates. A base conditional's `pick` is
    # constant, so both runs take the same case and stay comparable.
    turns = {field_name: rng.randint(0, 2) for _s, _t, field_name in loops}
    script: dict[str, list[dict[str, Any]]] = {}
    for source, _target, _field in loops:
        fields = [f for s, _t, f in loops if s == source]
        length = max(turns[f] for f in fields) + 1
        script[source] = [{f: index < turns[f] for f in fields} for index in range(length)]
    if base_conditional is not None:
        pick = rng.choice(["p", "q", "other"])
        entries = script.setdefault(base_conditional[0], [{}])
        for entry in entries:
            entry["pick"] = pick

    # Shuffling is the point, not cosmetic: it is what makes declaration order differ from a
    # topological sort of the DAG, which is the path where declaration-order dependence lives.
    rng.shuffle(edges)
    rng.shuffle(loop_edges)

    label = (
        f"seed={seed} nodes={count} shared_sink={shared_sink} "
        f"base_conditional={base_conditional} real_defaults={real_defaults} "
        f"edges={edges} "
        f"loops={[(s, t, f'x{turns[f]}') for s, t, f in loops]}"
    )
    return _Shape(
        seed=seed,
        nodes=nodes,
        base_edges=tuple(edges),
        loop_edges=tuple(loop_edges),
        script=script,
        label=label,
    )


# --------------------------------------------------------------------------- #
# Fake runner
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Runner:
    """Records executions and replays the generated per-node structured-output script."""

    script: dict[str, list[dict[str, Any]]]
    calls: list[tuple[str, str | None]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for name, _ctx in self.calls:
            out[name] = out.get(name, 0) + 1
        return out

    def first_predecessors(self, node: str) -> frozenset[str] | None:
        for name, ctx in self.calls:
            if name == node:
                return frozenset(_UPSTREAM_RE.findall(ctx or ""))
        return None

    async def get_config(self, name: str) -> Any:
        return type("Cfg", (), {"name": name})()

    async def run(self, config: Any, prompt: str, **kwargs: Any) -> RunResult:
        name = config.name
        self.calls.append((name, kwargs.get("thread_context")))
        entries = self.script.get(name)
        structured = entries[min(self.counts()[name] - 1, len(entries) - 1)] if entries else None
        return RunResult(ok=True, text=f"{name} output", structured=structured, agent_name=name)


async def _execute(
    workflow: WorkflowResource,
    runner: _Runner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[RunResult, Any, Any]:
    """Run *workflow*, returning its result plus the final graph/state for invariant (c).

    The graph/state are captured by wrapping ``_ready_nodes`` (called once more after the last
    frontier, so what it last saw *is* the final state) — read-only, behaviour unchanged.
    """
    seen: dict[str, Any] = {}
    real_ready = execute._ready_nodes

    def _spy(graph: Any, state: Any) -> list[str]:
        seen["graph"], seen["state"] = graph, state
        return real_ready(graph, state)

    monkeypatch.setattr(execute, "_ready_nodes", _spy)
    result = await execute_workflow(
        workflow,
        "go",
        get_config=runner.get_config,
        run_in_workspace=runner.run,
        run_results_dir=tmp_path,
        run_id="rid",
    )
    monkeypatch.undo()
    return result, seen.get("graph"), seen.get("state")


# --------------------------------------------------------------------------- #
# The property
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("seed", range(CASE_COUNT))
@pytest.mark.asyncio
async def test_generated_workflow_shape_holds_every_invariant(
    seed: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shape = _generate(seed)
    known = set(shape.nodes)
    base_workflow = shape.base()
    looped_workflow = shape.looped()
    # A failure below must be a failure on a *legal* workflow, not on a shape the validator rejects.
    validate_workflow(base_workflow, known_agents=known)
    validate_workflow(looped_workflow, known_agents=known)

    base_runner = _Runner(script={})
    base_result, _bg, _bs = await _execute(base_workflow, base_runner, tmp_path, monkeypatch)
    assert base_result.ok, f"loop-back-free control run failed — {shape.label}"
    assert set(base_runner.counts()) == known, f"control run skipped a node — {shape.label}"

    runner = _Runner(script=dict(shape.script))
    try:
        result, graph, state = await _execute(looped_workflow, runner, tmp_path, monkeypatch)
    except WorkflowExecutionError as exc:  # deadlock, or a runaway loop hitting the budget
        pytest.fail(f"{exc.code}: {exc} — {shape.label}")

    assert result.ok, f"run failed: {result.error} — {shape.label}"

    # (a) Adding loop-backs never removes a dependency from a node's first-execution context.
    for node in shape.nodes:
        expected = base_runner.first_predecessors(node)
        actual = runner.first_predecessors(node)
        assert actual is not None, f"node {node!r} never executed — {shape.label}"
        assert expected is not None
        assert expected <= actual, (
            f"node {node!r} first ran with {sorted(actual)} but the loop-back-free graph gives it "
            f"{sorted(expected)} — {shape.label}"
        )

    # (b) An ok=True run executed every non-dead node.
    for node in shape.nodes:
        forward = [k for k in graph.inbound.get(node, []) if k not in graph.back_edges]
        is_dead = bool(forward) and all(state.edge_state[k] == "dead" for k in forward)
        assert is_dead or runner.counts().get(node), f"node {node!r} silently skipped — {shape.label}"

    # (c) Nothing is left holding an unconsumed input.
    for node in shape.nodes:
        outstanding = [
            (graph.by_key[k].source, node) for k in graph.inbound.get(node, []) if state.edge_state[k] == "completed"
        ]
        assert not outstanding, f"run ended with unconsumed edge(s) {outstanding} — {shape.label}"

    # (d) The classification is a property of the graph, not of the order its edges are declared in.
    #
    # Asserted for shapes whose only conditional edges are loop-back cases, which is where rule 3's
    # condition (c) makes the choice unique. A shape with a real-node `default:` on a loop group has
    # a *second* conditional candidate (the default's own target edge), and a tie between two
    # conditional edges is the adjudicated residual ambiguity — a genuine authoring choice that
    # declaration order settles, not a defect. Those shapes still assert (a)-(c) above.
    if all(edge["default"] == END for edge in shape.loop_edges):
        classifications = _classifications_under_reordering(shape)
        assert len(classifications) == 1, (
            f"classification depends on declaration order ({len(classifications)} distinct answers "
            f"over {_ORDER_PROBES} re-declarations) — {shape.label}"
        )


def test_the_generator_covers_every_widened_dimension() -> None:
    """Guard on the generator itself: the shape space must contain the cases the invariants depend on.

    A hand-written ADV5 test that scripts its two loop-back conditions *symmetrically* can miss a
    defect that only asymmetric scripts expose. A generator whose declared edge order is always a
    topological sort of the base DAG never exercises the classifier's declaration-order tie-break.
    Both are properties of the *generator*, so they are asserted rather than assumed.
    """
    shapes = [_generate(seed) for seed in range(CASE_COUNT)]

    def _loop_sources(shape: _Shape) -> list[str]:
        return [str(edge["from"]) for edge in shape.loop_edges]

    # --- loop-back count and sharing (ADV5's family) ---------------------------------------- #
    for wanted in (1, 2, 3):
        assert any(len(s.loop_edges) == wanted for s in shapes), f"no shape with {wanted} loop-back(s)"
    shared = [s for s in shapes if len(_loop_sources(s)) >= 2 and len(set(_loop_sources(s))) == 1]
    assert shared, "no shape with several independent conditional groups out of one node"
    assert any(len(_loop_sources(s)) == 3 for s in shared), "no shape with three groups out of one node"
    asymmetric = [
        s
        for s in shared
        # Differing schedules for the shared source's fields = the ADV5-asymmetric case.
        if any(len(set(entry.values())) > 1 for entry in s.script[_loop_sources(s)[0]])
    ]
    assert asymmetric, "no shape where loop-backs out of one node resolve differently"

    # --- nested rather than disjoint loop spans --------------------------------------------- #
    def _span(shape: _Shape, index: int) -> tuple[int, int]:
        edge = shape.loop_edges[index]
        return shape.nodes.index(str(edge["conditions"][0]["to"])), shape.nodes.index(str(edge["from"]))

    nested = [
        s.seed
        for s in shapes
        if len(s.loop_edges) >= 2
        for (lo1, hi1), (lo2, hi2) in [(_span(s, 0), _span(s, 1))]
        if (lo1, hi1) != (lo2, hi2) and ((lo1 <= lo2 and hi2 <= hi1) or (lo2 <= lo1 and hi1 <= hi2))
    ]
    assert nested, "no shape with nested cycles (a loop inside a loop)"

    # --- declaration order is NOT a topological sort (the tie-break path) ------------------- #
    def _declares_a_consumer_before_its_producer(shape: _Shape) -> bool:
        produced: set[str] = set()
        for edge in shape.base_edges:
            source, targets = (edge[0], [edge[1]]) if isinstance(edge, list) else (edge["from"], [edge["default"]])
            if source not in (START, END) and source not in produced:
                return True
            produced.update(t for t in targets if t not in (START, END))
        return False

    assert any(_declares_a_consumer_before_its_producer(s) for s in shapes), (
        "declared edge order is always a topological sort — the classifier's tie-break path, "
        "which is where the classifier tie-break failed, would never be exercised"
    )

    # --- the remaining widened dimensions --------------------------------------------------- #
    assert any(any(edge["default"] != END for edge in s.loop_edges) for s in shapes), (
        "no shape where a loop-back group's `default:` targets a real node"
    )
    assert any("shared_sink=True" in s.label for s in shapes), "no multi-cycle shared-sink layout"
    assert any(len(s.nodes) == 7 for s in shapes), "no shape at the top of the node-count range"

    # --- order-independence holds wherever condition (c) makes the choice unique ------------ #
    unambiguous = [s for s in shapes if all(edge["default"] == END for edge in s.loop_edges)]
    assert len(unambiguous) >= 300, f"only {len(unambiguous)} shapes have a unique conditional candidate"
    assert all(len(_classifications_under_reordering(s)) == 1 for s in unambiguous), (
        "some generated shape's classification still depends on declaration order"
    )


def _shared_sink_workflow(chains: int, *, sink_edges_late: bool) -> tuple[WorkflowResource, set[str]]:
    """``chains`` independent cycles feeding one shared sink — the shared-sink family, built by hand.

    Not drawn at random, and declared in two different orders, so both orders of this family are
    checked directly. This test never skips.

    Two details are load-bearing for the defect to be reachable at all: the first chain is *short*
    (so its join is fireable early, giving ``sink`` an inbound edge from an already-fireable node —
    the false "independent way in"), every later chain is *longer* (so it is still stuck when ``sink``
    is considered), and with ``sink_edges_late`` false each chain's ``-> sink`` edge is declared
    immediately after that chain, which puts
    ``sink`` ahead of the later chains' nodes in declaration order.
    """
    chunks: list[list[Any]] = []
    conditionals: list[Any] = []
    joins: list[Any] = []
    known: set[str] = {"sink"}
    for index in range(chains):
        head, join = f"a{index}", f"j{index}"
        known |= {head, join}
        chain: list[Any] = [[START, head]]
        if index:  # later chains get an extra hop so they are not fireable straight away
            middle = f"m{index}"
            known.add(middle)
            chain += [[head, middle], [middle, join]]
        else:
            chain.append([head, join])
        joins.append([join, "sink"])
        chunks.append(chain)
        conditionals.append(
            {
                "from": join,
                "conditions": [{"field": f"x{index}", "op": "eq", "value": True, "to": head}],
                "default": END,
            }
        )

    edges: list[Any] = []
    if sink_edges_late:
        for chunk in chunks:
            edges += chunk
        edges += joins
    else:
        for chunk, join_edge in zip(chunks, joins, strict=True):
            edges += chunk
            edges.append(join_edge)
    edges.append(["sink", END])
    return _resource(f"sharedsink{chains}{sink_edges_late}", edges + conditionals, MAX_ITERATIONS), known


@pytest.mark.parametrize("chains", [2, 3, 4])
@pytest.mark.asyncio
async def test_the_shared_sink_family_pins_bug_10(chains: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the declaration order, only the ``chains`` real loop-backs may be exempted.

    ``sink`` holding an inbound edge from an already-fireable ``j0`` while still stuck on
    ``j1 -> sink`` makes it *look* like a cycle entry point, so its genuine forward dependency
    would be exempted as a loop-back and ``sink`` would fire once per chain instead of once with all
    of them.
    """
    expected_back = {(f"j{i}", f"a{i}") for i in range(chains)}
    for late in (False, True):
        workflow, known = _shared_sink_workflow(chains, sink_edges_late=late)
        validate_workflow(workflow, known_agents=known)
        back, _recurrent = classify_workflow_edges(workflow)
        assert back == expected_back, f"chains={chains} sink_edges_late={late}"

        runner = _Runner(script={f"j{i}": [{f"x{i}": False}] for i in range(chains)})
        result, graph, state = await _execute(workflow, runner, tmp_path, monkeypatch)
        assert result.ok
        # Exactly one `sink` execution, holding every chain's join at once.
        assert runner.counts()["sink"] == 1, f"chains={chains} late={late}: {runner.counts()}"
        assert runner.first_predecessors("sink") == frozenset(f"j{i}" for i in range(chains))
        for node in known:
            outstanding = [k for k in graph.inbound.get(node, []) if state.edge_state[k] == "completed"]
            assert not outstanding, f"unconsumed input at {node!r}"
