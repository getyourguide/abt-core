"""``execute_workflow``: the public entry point wiring graph, classification, state machine, and
scheduling together into one end-to-end run.

The only module in the package that needs to know about all four — everything else stays
importable on its own for targeted tests or reuse (e.g. ``abt graph``/``abt doctor`` reusing
``static_classification.py`` without pulling in the runtime executor).
"""

from __future__ import annotations

import asyncio
import contextvars
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from abt.contracts.confirmation import current_confirmation_gate
from abt.contracts.sinks import RunOutputSink, current_agent_own_turn
from abt.contracts.types import RunResult
from abt.core.components.dependency_executor import (
    _dep_output_text,
    _upstream_block_for_result,
    inherited_stop,
    upstream_stopped_notice,
)
from abt.core.components.workspace_phase import attach_dep_chain_context
from abt.infra.concurrency import resolve_env_budget
from abt.infra.debug_log import log_debug_event, preview_text_for_log
from abt.infra.io.path_sanitize import safe_path_segment
from abt.infra.llm.image_support import ImageAttachment
from abt.log import get_logger
from abt.output.sink import NullRunOutputSink
from abt.workflows.schema import START

from .graph import _build_graph
from .scheduling import (
    WorkflowExecutionError,
    _deadlock_error,
    _finalize,
    _frontier_batches,
    _max_iterations_error,
    _node_counts_line,
)
from .state_machine import (
    _activate_outbound,
    _consume_inbound,
    _NodeInvocation,
    _propagate_dead,
    _ready_nodes,
    _record_terminals,
    _RunState,
    _stalled_nodes,
)

if TYPE_CHECKING:
    from abt.checkpoint.spec import CheckpointSpec
    from abt.core.components.stream_processor import StreamProcessor
    from abt.runtime import AgentConfig
    from abt.workflows import WorkflowResource

logger = get_logger(__name__)

ConfigResolver = Callable[[str], Awaitable["AgentConfig"]]
RunInWorkspace = Callable[..., Awaitable[RunResult]]
FetchSourceNode = Callable[[str], Awaitable[RunResult]]
RenderPromptNode = Callable[[str, dict[str, str]], Awaitable[RunResult]]
DispatchExposureNode = Callable[[str, RunResult], Awaitable[RunResult]]


def _merge_images(
    cli_images: list[ImageAttachment] | None,
    node_images: dict[str, list[ImageAttachment]] | None,
    inv: _NodeInvocation,
) -> list[ImageAttachment] | None:
    """Return images for an agent node, or None if it has none.

    CLI ``--image`` attaches only at the workflow's entry (no predecessors) — it's the
    user's own upload, not tied to any one source. Source-provided images attach only to
    the agent node(s) whose direct predecessor is that source (or a chain of "prompt" nodes
    relaying it — see ``node_images`` in ``execute_workflow``), keyed by node name, so a
    workflow with several image-bearing sources (Slack, Jira, GitHub, ...) routes each
    source's images only to its own downstream agent(s) instead of pooling every source's
    images onto every entry agent.
    """
    merged: list[ImageAttachment] = []
    if not inv.predecessors and cli_images:
        merged.extend(cli_images)
    if node_images:
        for pred in inv.predecessors:
            merged.extend(node_images.get(pred, ()))
    return merged or None


async def _resolve_node_prompt(node: str, inherited: str, upstream_outputs: dict[str, str]) -> str:
    """A node enriches its inherited turn with its OWN ``retrievers:``.

    A node that declares no ``retrievers:`` keeps the inherited dispatch prompt unchanged.
    """
    resolver = current_agent_own_turn.get()
    if resolver is None:
        return inherited
    own_prompt = await resolver(node, inherited, upstream_outputs)
    return inherited if own_prompt is None else own_prompt


#: One completed node execution, in walk order — the unit a paused walk is replayed from.
Completion = tuple[str, RunResult]
OnPause = Callable[[str, list[Completion]], Awaitable[None]]


def _seed_queues(seed_results: list[Completion] | None) -> dict[str, deque[RunResult]]:
    queues: dict[str, deque[RunResult]] = {}
    for node, result in seed_results or ():
        queues.setdefault(node, deque()).append(result)
    return queues


def _warn_unreplayed(workflow: WorkflowResource, seeds: dict[str, deque[RunResult]]) -> None:
    leftover = sorted(node for node, queue in seeds.items() if queue)
    if leftover:
        logger.warning(
            "[WORKFLOW] %s: resumed result(s) for node(s) %s were never replayed — the workflow no longer "
            "reaches them (edited between pause and resume?); their recorded output was discarded",
            workflow.name,
            leftover,
        )


async def execute_workflow(
    workflow: WorkflowResource,
    prompt: str,
    *,
    get_config: ConfigResolver,
    run_in_workspace: RunInWorkspace | None = None,
    node_kinds: dict[str, str] | None = None,
    fetch_source_node: FetchSourceNode | None = None,
    render_prompt_node: RenderPromptNode | None = None,
    dispatch_exposure_node: DispatchExposureNode | None = None,
    run_results_dir: Path,
    run_id: str,
    thread_context: str | None = None,
    progress_sink: RunOutputSink | None = None,
    deadline_check: Callable[[], bool] | None = None,
    thread_id: str | None = None,
    checkpoint_spec: CheckpointSpec | None = None,
    stream_processor: StreamProcessor | None = None,
    tags_inherit: bool = True,
    seed_results: list[Completion] | None = None,
    on_pause: OnPause | None = None,
    images: list[ImageAttachment] | None = None,
    source_collected_images: dict[str, list[ImageAttachment]] | None = None,
) -> RunResult:
    """Run *workflow* end to end and return the terminal path's rolled-up :class:`RunResult`.

    *get_config* resolves one node name to its compiled :class:`~abt.runtime.AgentConfig`;
    *run_in_workspace* defaults to :func:`~abt.core.orchestrator.agent_run.run_agent_in_workspace`
    (injectable for tests). *node_kinds* classifies node names (as produced by
    :func:`~abt.workflows.resolve_workflow_node_kinds`); any node absent from it, or when
    *node_kinds* itself is ``None``, is treated as ``"agent"`` — today's exact behavior. A node
    classified as ``"source"`` is fetched via *fetch_source_node* instead of *run_in_workspace*,
    and its :class:`RunResult` flows into the dependency/upstream-output machinery unchanged.
    Raises :class:`WorkflowExecutionError` with ``code="E_WORKFLOW_MISSING_SOURCE_FETCHER"`` if a
    source node is reached with no *fetch_source_node* provided, and with
    ``code="E_WORKFLOW_MAX_ITERATIONS"`` when a node's next execution would exceed the
    workflow's per-node budget (rule 8).

    *seed_results* resumes a walk (a HITL-gated node approved on a later dispatch): the
    ordered completion log the earlier dispatch handed *on_pause*, plus the resumed node's own
    result. The walk replays it through the same state machine from ``START`` — whenever a
    scheduled node still has a recorded result queued, that result stands in for running it —
    so the frontier it ends on is exactly what was left: completed fan-out siblings stay done,
    not-yet-run ones are scheduled, a cycle resumes on the iteration it paused in, and nothing
    runs twice. A seeded result the walk never reaches is logged as a warning.

    *on_pause*, when given, is awaited as ``on_pause(paused_node, completions)`` before the walk
    halts on a ``paused_for_approval`` node — *completions* is every node execution that
    completed so far, in walk order (the log a later resume seeds from).
    """
    if run_in_workspace is None:
        from abt.core.orchestrator.agent_run import run_agent_in_workspace

        run_in_workspace = run_agent_in_workspace
    node_kinds = node_kinds or {}

    graph = _build_graph(workflow)
    state = _RunState(
        edge_state=dict.fromkeys(graph.by_key, "pending"),
        counts=dict.fromkeys(graph.nodes, 0),
    )
    max_concurrent = resolve_env_budget("ABT_SEQUENTIAL_MAX_CONCURRENCY")
    # The progress label is "step n of N", so n is the node's place in the graph; a loop's
    # ``inv.iteration`` is 1 for every node that has not looped yet.
    node_position = {name: i for i, name in enumerate(graph.nodes, start=1)}
    config_cache: dict[str, AgentConfig] = {}
    #: Source nodes' own images, plus each "prompt"-kind node's relayed union of its
    #: predecessors' images — prompt nodes are pure passthroughs, so a source's images reach
    #: an agent even across a `source -> prompt -> agent` chain. Agent nodes are deliberately
    #: never added here, which is what stops re-attachment past the first agent (see
    #: `_merge_images`). This initial copy only matters for sources seeded from a prior dispatch
    #: (resume) that won't re-run here; a source that fetches during this run populates
    #: `source_collected_images` lazily as it runs, so the "source" branch below re-reads it live.
    node_images: dict[str, list[ImageAttachment]] = dict(source_collected_images or {})

    logger.info(
        "[WORKFLOW] START workflow=%r nodes=%d run_id=%s max_iterations=%s",
        workflow.name,
        len(graph.nodes),
        run_id,
        workflow.max_iterations,
    )
    # Rule 1: START's outbound edges activate the run.
    _activate_outbound(graph, state, START, None)
    pending_seeds = _seed_queues(seed_results)
    completions: list[Completion] = []

    step = 0
    while True:
        _propagate_dead(graph, state)
        ready = _ready_nodes(graph, state)
        if not ready:
            # Rule 6: nothing runnable, nothing in flight (frontiers are barriers) — but "done"
            # and "stuck" must not look alike. Anything that never executed and is not dead means
            # the walk stalled with work outstanding.
            stalled = _stalled_nodes(graph, state)
            if stalled:
                logger.error(
                    "[WORKFLOW] %s: deadlock — node(s) %s outstanding at an exhausted frontier",
                    workflow.name,
                    sorted(stalled),
                )
                raise _deadlock_error(workflow, stalled, state.counts)
            break
        step += 1

        # Rule 8: checked BEFORE the attempt that would exceed the budget.
        if workflow.max_iterations is not None:
            for node in ready:
                if state.counts[node] + 1 > workflow.max_iterations:
                    logger.warning(
                        "[WORKFLOW] %s: node %r hit max_iterations=%d",
                        workflow.name,
                        node,
                        workflow.max_iterations,
                    )
                    raise _max_iterations_error(workflow, node, state.counts)

        invocations: list[_NodeInvocation] = []
        for node in ready:
            predecessors = _consume_inbound(graph, state, node)
            state.counts[node] += 1
            invocations.append(_NodeInvocation(node=node, predecessors=predecessors, iteration=state.counts[node]))
        log_debug_event(
            "[WORKFLOW]",
            "frontier",
            workflow=workflow.name,
            step=step,
            nodes=[i.node for i in invocations],
            iterations={i.node: i.iteration for i in invocations},
        )

        async def _run_non_agent_node(node: str, inv: _NodeInvocation, awaitable: Awaitable[RunResult]) -> RunResult:
            t0 = time.monotonic()
            if progress_sink is not None:
                progress_sink.begin_agent_span(node, node_position[node], len(graph.nodes))
            try:
                result = await awaitable
            except BaseException as exc:
                if progress_sink is not None:
                    progress_sink.end_agent_span(
                        node, elapsed_s=time.monotonic() - t0, ok=False, error=str(exc).strip() or type(exc).__name__
                    )
                raise
            if progress_sink is not None:
                progress_sink.end_agent_span(
                    node, elapsed_s=time.monotonic() - t0, ok=result.ok, error=result.error or ""
                )
            return result

        async def _run_one(inv: _NodeInvocation) -> RunResult:
            node = inv.node
            upstream_outputs = {p: _dep_output_text(state.results[p]) for p in inv.predecessors if p in state.results}

            if node_kinds.get(node) == "source":
                if fetch_source_node is None:
                    raise WorkflowExecutionError(
                        f"Workflow {workflow.name!r}: node {node!r} is a source but no "
                        "fetch_source_node was provided to execute_workflow",
                        code="E_WORKFLOW_MISSING_SOURCE_FETCHER",
                    )
                result = await _run_non_agent_node(node, inv, fetch_source_node(node))
                # `source_collected_images` is populated by the fetcher during the awaited
                # call above (fetch happens lazily as the workflow walks), so the upfront
                # `node_images` seed taken before any node ran is stale for this source —
                # re-read the live dict now that this node's own fetch has actually happened.
                if source_collected_images is not None:
                    imgs = source_collected_images.get(node)
                    if imgs:
                        node_images[node] = imgs
                pred_results = tuple(state.results[p] for p in inv.predecessors if p in state.results)
                return attach_dep_chain_context(result, dep_results=pred_results, agent_name=node)

            if node_kinds.get(node) == "prompt":
                if render_prompt_node is None:
                    raise WorkflowExecutionError(
                        f"Workflow {workflow.name!r}: node {node!r} is a prompt but no "
                        "render_prompt_node was provided to execute_workflow",
                        code="E_WORKFLOW_MISSING_PROMPT_RENDERER",
                    )
                result = await _run_non_agent_node(node, inv, render_prompt_node(node, upstream_outputs))
                pred_results = tuple(state.results[p] for p in inv.predecessors if p in state.results)
                # The rendered task may embed a stopped agent's partial output via ``upstream('name')``;
                # without this the stop ends here and the agent that receives the task is never told.
                if result.stop is None and (stop := inherited_stop(pred_results)) is not None:
                    result = replace(result, stop=stop)
                relayed = [img for p in inv.predecessors for img in node_images.get(p, ())]
                if relayed:
                    node_images[node] = relayed
                return attach_dep_chain_context(result, dep_results=pred_results, agent_name=node)

            if node_kinds.get(node) == "exposure":
                if dispatch_exposure_node is None:
                    raise WorkflowExecutionError(
                        f"Workflow {workflow.name!r}: node {node!r} is an exposure but no "
                        "dispatch_exposure_node was provided to execute_workflow",
                        code="E_WORKFLOW_MISSING_EXPOSURE_DISPATCHER",
                    )
                if len(inv.predecessors) != 1:
                    raise WorkflowExecutionError(
                        f"Workflow {workflow.name!r}: exposure node {node!r} has "
                        f"{len(inv.predecessors)} predecessors — an exposure dispatches exactly "
                        "one upstream result and cannot fan in from multiple nodes",
                        code="E_WORKFLOW_EXPOSURE_FAN_IN",
                    )
                upstream_result = (
                    state.results[inv.predecessors[0]]
                    if inv.predecessors[0] in state.results
                    else RunResult(ok=False, error="exposure node has no predecessor result", agent_name=node)
                )
                return await _run_non_agent_node(node, inv, dispatch_exposure_node(node, upstream_result))

            if node not in config_cache:
                config_cache[node] = await get_config(node)
            config = config_cache[node]
            if tags_inherit and workflow.tags:
                merged_tags = list(dict.fromkeys([*config.tags, *workflow.tags]))
                config = replace(config, tags=merged_tags)

            # A "prompt"-kind predecessor's output IS the task itself (that's the entire point
            # of a prompt node) — it becomes `inherited`, not a <upstream_agent> context block.
            # Every other predecessor kind (source, agent) still only supplies context.
            prompt_preds = [p for p in inv.predecessors if node_kinds.get(p) == "prompt"]
            context_preds = [p for p in inv.predecessors if p not in prompt_preds]
            pred_results = tuple(state.results[p] for p in inv.predecessors if p in state.results)
            blocks = [_upstream_block_for_result(p, state.results[p]) for p in context_preds if p in state.results]
            if notice := upstream_stopped_notice(pred_results):
                blocks.append(notice)
            context_blocks = ([thread_context] if thread_context else []) + blocks
            node_thread_context = "\n\n".join(context_blocks) if context_blocks else None
            # The entry prompt is only a real "no own turn" fallback for a frontier node with no
            # predecessors. A downstream node with predecessors that declares no prompts/sources
            # of its own must inherit "" instead, so build_messages promotes its predecessor's
            # output to be the task itself rather than re-showing the workflow's original entry
            # prompt (which may still carry unresolved upstream()/source() calls meant for node 1).
            if prompt_preds:
                inherited = "\n\n".join(_dep_output_text(state.results[p]) for p in prompt_preds if p in state.results)
            elif not inv.predecessors:
                inherited = prompt
            else:
                inherited = ""
            node_prompt = await _resolve_node_prompt(node, inherited, upstream_outputs)

            node_segment = safe_path_segment(node)
            sub_run_id = f"{run_id}__{node_segment}_i{inv.iteration}"
            node_thread_id = f"{thread_id}::{node}" if thread_id is not None else None
            log_debug_event(
                "[WORKFLOW]",
                "node_begin",
                workflow=workflow.name,
                node=node,
                iteration=inv.iteration,
                predecessors=list(inv.predecessors),
                thread_context_chars=len(node_thread_context or ""),
                prompt_preview=preview_text_for_log(node_prompt),
            )
            if progress_sink is not None:
                progress_sink.begin_agent_span(node, node_position[node], len(graph.nodes))
            t0 = time.monotonic()
            try:
                result = await run_in_workspace(
                    config,
                    node_prompt,
                    thread_context=node_thread_context,
                    output_sink=NullRunOutputSink(),
                    deadline_check=deadline_check,
                    thread_id=node_thread_id,
                    run_results_dir=run_results_dir,
                    run_id=sub_run_id,
                    stream_processor=stream_processor,
                    # Forward the dispatch's active gate so a node declaring
                    # ``confirmation_required`` tools prompts the same human.
                    confirmation_gate=current_confirmation_gate.get(),
                    checkpoint_spec=checkpoint_spec,
                    extra_dep_results=tuple(pred_results),
                    images=_merge_images(images, node_images, inv),
                )
            except BaseException as exc:
                if progress_sink is not None:
                    progress_sink.end_agent_span(
                        node,
                        elapsed_s=time.monotonic() - t0,
                        ok=False,
                        error=str(exc).strip() or type(exc).__name__,
                    )
                raise
            if progress_sink is not None:
                progress_sink.end_agent_span(
                    node,
                    elapsed_s=result.elapsed_seconds,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    ok=result.ok,
                    error=result.error or "",
                )
            return result

        async def _run_one_safe(inv: _NodeInvocation) -> RunResult | Exception:
            try:
                return await _run_one(inv)
            except Exception as exc:
                return exc

        # Replay: a node with a recorded result queued (resume) is "executed" with it, in the same
        # frontier it originally ran in, so edge consumption/activation is identical to the walk
        # that paused.
        outcomes: list[RunResult | Exception] = []
        ordered: list[_NodeInvocation] = []
        to_run: list[_NodeInvocation] = []
        for inv in invocations:
            queue = pending_seeds.get(inv.node)
            if queue:
                ordered.append(inv)
                outcomes.append(queue.popleft())
            else:
                to_run.append(inv)
        for batch in _frontier_batches(to_run, max_concurrent):
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(_run_one_safe(i), context=contextvars.copy_context()) for i in batch]
            ordered.extend(batch)
            outcomes.extend(t.result() for t in tasks)

        failure: tuple[str, str] | None = None
        paused: RunResult | None = None
        succeeded: list[tuple[_NodeInvocation, RunResult]] = []
        for inv, outcome in zip(ordered, outcomes, strict=True):
            if isinstance(outcome, Exception):
                err = str(outcome).strip() or type(outcome).__name__
                logger.warning("[WORKFLOW] node %r raised (%s): %s", inv.node, type(outcome).__name__, err)
                failure = failure or (inv.node, err)
                continue
            # A node paused mid-interrupt (Slack/Jira gate posted, resume happens on a later
            # dispatch) is NOT a failure — the run itself didn't error, a human just hasn't
            # answered yet. Must be checked before ``.ok``: a pause that fires before any
            # response text was produced (e.g. the model's very first tool call is the gated
            # one) sets ``ok=False`` on its ``RunResult`` (see head_execution.py's
            # had_text-vs-not split) — checking ``.ok`` first would misclassify that as a
            # hard failure and skip straight to the error path, never reaching this branch
            # or posting the pending-approval batch.
            if outcome.warning == "paused_for_approval":
                logger.info("[WORKFLOW] node %r paused for approval — halting workflow walk", inv.node)
                paused = paused or outcome
                continue
            if not outcome.ok:
                logger.warning("[WORKFLOW] node %r failed: %s", inv.node, outcome.error)
                failure = failure or (inv.node, outcome.error or "")
                continue
            succeeded.append((inv, outcome))

        for inv, result in succeeded:
            state.results[inv.node] = result
            state.history.append(result)
            completions.append((inv.node, result))
            _activate_outbound(graph, state, inv.node, result)
            _record_terminals(graph, state, inv.node, result)
            log_debug_event(
                "[WORKFLOW]",
                "node_end",
                workflow=workflow.name,
                node=inv.node,
                iteration=inv.iteration,
                ok=result.ok,
                output_preview=preview_text_for_log(_dep_output_text(result)),
            )

        if failure is not None:
            _warn_unreplayed(workflow, pending_seeds)
            node, err = failure
            return _finalize(
                workflow,
                state,
                failed=RunResult(ok=False, error=f"Workflow node '{node}' failed: {err}"),
            )

        # ``_finalize``'s ``failed=`` param means "stop here, this is the terminal result" — not
        # literally a failure. ``paused`` keeps its own ``ok``/``warning="paused_for_approval"``
        # (``ok`` is False when the pause fires before any text — see head_execution.py) so the
        # caller (``coordinator.py``) still recognizes it via ``.warning`` and posts the
        # pending-approval message instead of reporting an error.
        if paused is not None:
            _warn_unreplayed(workflow, pending_seeds)
            if on_pause is not None:
                await on_pause(paused.agent_name, list(completions))
            return _finalize(workflow, state, failed=paused)

    _warn_unreplayed(workflow, pending_seeds)
    logger.info(
        "[WORKFLOW] DONE workflow=%r steps=%d %s",
        workflow.name,
        step,
        _node_counts_line(workflow.name, state.counts),
    )
    return _finalize(workflow, state, failed=None)
