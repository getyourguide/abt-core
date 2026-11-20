"""Execute a compiled ``workflows/*.yaml`` workflow: walk the edge IR and run its agents.

This is the runtime half of workflows: :mod:`abt.workflows` builds and validates
the IR (:class:`~abt.workflows.WorkflowResource`), ``abt graph`` renders it, and this module
*runs* it. Nothing here re-implements agent invocation: one node execution is exactly one
``run_in_workspace`` call (the same recursive entry point every node uses), so every node keeps its own ``RunResult``, ``run_id``,
workspace directory, on-node-success exposure firing, and own-turn composition.

Edge-activation model:

1. Run start: ``START``'s outbound edges activate.
2. On node completion: each outbound plain edge activates; for a conditional group exactly
   the selected case's edge activates and **every sibling case edge becomes dead**.
3. Runnable: node N is runnable when every inbound edge is decided — or pending on a source
   that can only ever fire by going through N first — and at least one is completed. See the
   fixed-point formulation below.
4. Dead propagation: if every inbound edge of N is dead, N is dead and its outbound edges
   become dead.
5. ``END`` is a per-path sink — it completes *that path only* and never cancels siblings.
6. The run ends when nothing is runnable and nothing is in flight — **and that is distinguished
   from deadlock**: if nothing is runnable but some node never executed and is not dead, *or*
   some node is holding an unconsumed ``completed`` inbound edge, this raises
   ``E_WORKFLOW_DEADLOCK`` rather than returning a quietly-partial ``ok=True``.
7. Cycle re-entry: a loop-back activation clears the re-activated node's inbound edge state
   so it can become runnable again.
8. ``max_iterations`` is per node, checked *before* the attempt that would exceed it
   (``E_WORKFLOW_MAX_ITERATIONS``) — a node runs at most ``max_iterations`` times.
9. Operator ``conditions:`` are first-match-wins in declared order — delegated verbatim to
   :func:`~abt.runtime.routing_common.evaluate_conditions`, never re-implemented here.
10. ``default:`` is required on every conditional group (enforced at the IR layer); a group
    that somehow reaches us with an empty default ends that path with a warning instead of
    crashing.

Rule 3, precisely: loop-back vs. forward is decided **statically**, once
------------------------------------------------------------------------
Read literally, rule 3 ("every inbound edge completed-or-dead") deadlocks any cycle at *entry*:
at run start ``plan``'s inbound edges are ``START->plan`` (completed) *and* the loop-back
``join->plan`` (neither completed nor dead), so ``plan`` could never start — yet rule 1 says it
must. So some inbound edges have to be exempt from the barrier, and the only question is which.

That question — *can this edge's source ever fire without its target having fired first?* — is a
**structural property of the graph**, not run state. It is answered once, in
:func:`~.static_classification.classify_back_edges` (plus :func:`~.static_classification._recurrent_edges`
for the cycle-re-entry half), and runtime rule 3 then reduces to :func:`~.state_machine._edge_blocks`,
which does no searching at all:

* a **loop-back** inbound edge never blocks;
* a **forward** inbound edge blocks until ``completed``/``dead``;
* a forward edge already consumed by an earlier execution of this node blocks again only if it is
  *recurrent* (its source fires again on each turn of the cycle) **and** that source can still
  deliver on the current turn (:func:`~.state_machine._deliverable_nodes` — the one genuinely
  run-state part of rule 3, see :func:`~.state_machine._edge_blocks` for why recurrence alone is
  not enough and why this particular reachability check is safe);
* plus rule 3's "at least one inbound edge is ``completed``" for the node to have work to do.

Deriving that distinction per blocked node from run state is unsound: reachability from the frontier
can fire a loop-back on partial context, and a fixed point over run state fires joins early or
deadlocks legal graphs.

Using the classification too bluntly at runtime is also unsound: a spent *recurrent* edge that
blocks its target unconditionally stalls ADV5 with asymmetric conditions and every nested cycle.
The runtime check that avoids this is :func:`~.state_machine._edge_blocks`, above.

All ten shapes (the two originals plus ADV1/ADV2/ADV5/ADV5-asymmetric/ADV6/ADV7/ADV12/nested
cycles) are pinned as regression tests in ``tests/unit/test_workflow_executor.py``, both at the
classifier grain and end to end, alongside a small-graph *property* test
(``test_workflow_executor_properties.py``) that generates fan-out/fan-in shapes with one or two
loop-backs and asserts the shape-independent invariants directly — every known defect in this
class violates one of them, so a new shape should be caught mechanically rather than by inventing
it by hand. Rule 6's ``E_WORKFLOW_DEADLOCK`` guard keeps the deadlock half
of that class loud rather than silent. If a further shape turns up, fix
:func:`~.static_classification.classify_back_edges` — do not add a runtime special case.

What the static classification buys, case by case:

* fan-in barrier (``[a, join]``/``[b, join]``): both are forward edges, so ``join`` waits for
  both — rule 3's original intent, preserved;
* branch fan-in (the design's worked example): the untaken branch is dead, dead-propagates to its
  ``-> join`` edge, and ``join`` runs with the one predecessor that did complete;
* cycle entry: the loop-back into the cycle head is classified back, so it never blocks entry;
* cycle re-entry: the head's ``START``-fed (non-recurrent) input is spent and therefore no longer
  blocking, while every input that *does* refresh each turn (recurrent) is waited for again —
  which is rule 7's "inbound edge state is cleared", made precise.

Scheduling is barrier-shaped (Pregel super-steps): every runnable node in the current frontier
runs concurrently — batched through ``asyncio.TaskGroup`` under the ``ABT_SEQUENTIAL_MAX_CONCURRENCY``
budget — then the frontier is recomputed. A path that reaches ``END`` simply stops contributing
activations; sibling paths keep being scheduled (rule 5).

Context flow is derived from topology: a node sees its
immediate predecessors' outputs, wrapped in the same ``<upstream_agent name="...">`` framing
(:func:`_upstream_block_for_result`).
"""

from .execute import (
    ConfigResolver,
    DispatchExposureNode,
    FetchSourceNode,
    RenderPromptNode,
    RunInWorkspace,
    execute_workflow,
)
from .graph import downstream_agent_nodes, workflow_node_names
from .scheduling import WorkflowExecutionError
from .static_classification import classify_workflow_edges

__all__ = [
    "ConfigResolver",
    "DispatchExposureNode",
    "FetchSourceNode",
    "RenderPromptNode",
    "RunInWorkspace",
    "WorkflowExecutionError",
    "classify_workflow_edges",
    "downstream_agent_nodes",
    "execute_workflow",
    "workflow_node_names",
]
