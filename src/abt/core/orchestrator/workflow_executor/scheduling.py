"""Turn state-machine decisions into concurrent execution batches, errors, and the rolled-up result.

Split out of the former ``workflow_executor.py``: the frontier-batching, error-message, and
result-rollup concerns that sit downstream of the state machine but do not themselves decide what
is runnable.
"""

from __future__ import annotations

from dataclasses import replace
from itertools import batched
from typing import TYPE_CHECKING

from abt.contracts.types import RunResult
from abt.core.components.workspace_phase import attach_dep_chain_context
from abt.exceptions import RuntimeExecutionError

if TYPE_CHECKING:
    from abt.workflows import WorkflowResource

    from .state_machine import _NodeInvocation, _RunState


class WorkflowExecutionError(RuntimeExecutionError):
    """A workflow could not be executed to completion (``E_WORKFLOW_*`` runtime codes)."""


def _frontier_batches(nodes: list[_NodeInvocation], max_concurrent: int) -> list[list[_NodeInvocation]]:
    """Split a runnable frontier into waves of at most *max_concurrent* nodes."""
    if not nodes:
        return []
    if max_concurrent >= len(nodes):
        return [nodes]
    return [list(chunk) for chunk in batched(nodes, max_concurrent)]


def _node_counts_line(workflow_name: str, counts: dict[str, int]) -> str:
    """One-line per-node execution census — surfaces in the footnote and in error messages."""
    executed = [f"{name}×{n}" for name, n in counts.items() if n]
    return f"Workflow '{workflow_name}' nodes: {', '.join(executed) if executed else '(none executed)'}"


def _max_iterations_error(workflow: WorkflowResource, node: str, counts: dict[str, int]) -> WorkflowExecutionError:
    limit = workflow.max_iterations
    return WorkflowExecutionError(
        f"Workflow '{workflow.name}': node '{node}' would run {counts[node] + 1} time(s), exceeding "
        f"max_iterations={limit}. {_node_counts_line(workflow.name, counts)}",
        code="E_WORKFLOW_MAX_ITERATIONS",
        exit_code=1,
    )


def _deadlock_error(workflow: WorkflowResource, stalled: list[str], counts: dict[str, int]) -> WorkflowExecutionError:
    return WorkflowExecutionError(
        f"Workflow '{workflow.name}': deadlock — nothing is runnable but node(s) {sorted(stalled)} "
        f"are still outstanding (never executed and not dead, or holding an unconsumed input). "
        f"{_node_counts_line(workflow.name, counts)}",
        code="E_WORKFLOW_DEADLOCK",
        exit_code=1,
    )


def _nested_dep_result_ids(results: list[RunResult]) -> set[int]:
    """Every ``RunResult`` reachable through someone else's ``dep_results`` tree, by identity.

    Prompt/source nodes now carry their own predecessors as ``dep_results`` (so a mid-workflow
    exposure sees the full upstream chain, see ``execute._run_one``). ``state.history`` still lists
    every node flatly, so a node reachable both directly in history *and* nested under another
    history entry's ``dep_results`` must only be counted once in :func:`_finalize`'s totals.
    """
    seen: set[int] = set()
    stack = list(results)
    while stack:
        current = stack.pop()
        for dep in current.dep_results:
            if id(dep) not in seen:
                seen.add(id(dep))
                stack.append(dep)
    return seen


def _finalize(workflow: WorkflowResource, state: _RunState, *, failed: RunResult | None) -> RunResult:
    """Roll every executed node up into one :class:`RunResult` (tokens/tools/agents + footnote).

    The terminal path's own result is the head; every other node execution not already nested
    under another node's ``dep_results`` becomes a ``dep_results`` entry, so
    :func:`attach_dep_chain_context` produces the chain-total footnote for a chain of predecessors
    — without double-counting a node reachable both flatly and via nesting.
    """
    head: RunResult
    deps: tuple[RunResult, ...]
    nested_ids = _nested_dep_result_ids(state.history)
    if failed is not None:
        head, deps = failed, tuple(r for r in state.history if id(r) not in nested_ids)
    else:
        candidate = state.terminal if state.terminal is not None else (state.history[-1] if state.history else None)
        if candidate is None:
            head, deps = RunResult(ok=True, text="", warning="workflow executed no nodes"), ()
        else:
            head = candidate
            source = state.terminal_source if state.terminal is not None else candidate
            deps = tuple(r for r in state.history if r is not source and id(r) not in nested_ids)
    # ``head`` may already carry its own (correct, nested) ``dep_results`` — e.g. an agent
    # node's own turn already rolled its predecessors up via `attach_dep_chain_context`. Merge
    # rather than replace, or a merge that lands on an empty ``deps`` (everything already
    # reachable via nesting) would wipe that existing chain down to nothing.
    out = (
        attach_dep_chain_context(head, dep_results=head.dep_results + deps, agent_name=head.agent_name or workflow.name)
        if deps
        else replace(head, agent_name=head.agent_name or workflow.name)
    )
    census = _node_counts_line(workflow.name, state.counts)
    footnote = f"{out.footnote}\n{census}" if out.footnote else census
    return replace(out, footnote=footnote)
