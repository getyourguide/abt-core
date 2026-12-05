"""``abt dispatch -s <workflow>``: bind run-scoped context, then walk the workflow IR.

This module is the *glue* between the dispatch surface and
:func:`~abt.core.orchestrator.workflow_executor.execute_workflow` (the pure topology walk):
it activates the project/profile, validates ``--mock-source`` against the workflow's own
agents, resolves the checkpoint spec + approvals gate, and binds the two run-scoped
contextvars every node execution reads ambiently —

* :data:`~abt.contracts.sinks.current_node_success_sink` — agent-grain exposures/transformers
  fire the instant each node completes, so a workflow needs no workflow-grain
  exposure surface of its own; and
* :data:`~abt.contracts.sinks.current_agent_own_turn` — each node composes its OWN turn from
  its own ``prompts:``/``sources:``/``retrievers:``, which is also what makes
  ``--mock-sources`` reach mid-workflow nodes.

Everything topological lives in the executor; everything project/profile/manifest-shaped lives
here.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.artifacts.context_files import run_contexts_scope
from abt.artifacts.run_config import resolve_checkpoint_spec
from abt.checkpoint.thread_id import CheckpointConfigError, resolve_thread_id
from abt.commands.dispatch_run.compose_phase import (
    build_agent_own_turn_resolver,
    build_exposure_node_dispatcher,
    build_prompt_node_renderer,
    build_source_node_fetcher,
)
from abt.context import VarCallable, render_prompt_override
from abt.contracts.sinks import RunOutputSink, current_agent_own_turn, current_node_success_sink
from abt.contracts.steering import steering_scope
from abt.contracts.types import RunResult
from abt.core.orchestrator.workflow_executor import downstream_agent_nodes, execute_workflow, workflow_node_names
from abt.exceptions import RuntimeExecutionError
from abt.infra.approvals.resume import ResumeOutcome
from abt.infra.config.settings import get_settings
from abt.infra.io.workspace import run_results_dir_from_workspace
from abt.infra.observability.hooks import observe_workflow_phase
from abt.log import get_logger
from abt.profiles.models import ProfileTarget
from abt.runtime.effective_config import GuardrailContext, get_guardrail_context, guardrail_context_scope
from abt.selector import SelectedAgent
from abt.workflows import resolve_workflow_entry_node, resolve_workflow_node_kinds

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.workflows import WorkflowResource

logger = get_logger(__name__)

__all__ = ["run_workflow_dispatch"]


def _node_context(*, downstream_stage: bool, token_budget_scope: str | None = None) -> GuardrailContext:
    """The ambient guardrail context extended with what the workflow knows about one node.

    Keys the workflow has nothing to say about (no ``token_budget_scope``) pass through from the ambient
    context, and every caller that resolves a node's middleware builds the context here, so the probe that
    decides whether to open the steering channel and the real build cannot disagree.
    """
    updates: dict[str, Any] = {"downstream_stage": downstream_stage}
    if token_budget_scope is not None:
        updates["token_budget_scope"] = token_budget_scope
    return replace(get_guardrail_context() or GuardrailContext(), **updates)


def _workflow_declares_steering(
    manifest: WritableManifest,
    nodes: list[str],
    node_kinds: dict[str, str],
    project_root: Path,
    *,
    downstream: frozenset[str] = frozenset(),
) -> bool:
    """Whether any agent node has the ``steering`` middleware (every first-stage agent does unless a layer turns it off).

    An agent whose middleware cannot be resolved here fails with its own error when the node runs, so it
    counts as not declaring it instead of failing the dispatch before any run has started.
    """
    from abt.artifacts import resource_to_node
    from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations

    for name in nodes:
        if node_kinds.get(name, "agent") != "agent" or name not in manifest.agents:
            continue
        try:
            with guardrail_context_scope(_node_context(downstream_stage=name in downstream)):
                declarations = _resolve_middleware_declarations(
                    resource_to_node(manifest.agents[name], project_root), manifest.project_config.for_agent(name)
                )
        except Exception:
            logger.debug("Steering: could not resolve the middleware of %r", name, exc_info=True)
            continue
        if any("steering" in entry for entry in declarations):
            return True
    return False


def _workflow_config_getter(
    workflow: WorkflowResource, get_config: Any, *, downstream: frozenset[str] = frozenset()
) -> Any:
    """*get_config* resolving every node under the workflow's own guardrail layer.

    The layer rides on the ambient :class:`GuardrailContext` — the same channel an entry agent's
    middleware reaches its delegates through — so the middleware merge stays the one place that
    ranks it against ``abt.yaml`` and the agent's frontmatter.
    """
    if workflow.token_budget_scope is None and not downstream:
        return get_config

    async def get_node_config(name: str, **kwargs: Any) -> Any:
        ctx = _node_context(downstream_stage=name in downstream, token_budget_scope=workflow.token_budget_scope)
        with guardrail_context_scope(ctx):
            return await get_config(name, **kwargs)

    return get_node_config


def _validate_mock_sources(
    workflow: WorkflowResource,
    manifest: WritableManifest,
    mock_sources: dict[str, str] | None,
) -> None:
    """Reject a ``--mock-source`` name that isn't one of *workflow*'s own source nodes.

    The accepted set is the workflow's source-node names — ``sources:`` is not an
    agent-grain ref; a source is a first-class workflow node.
    """
    if not mock_sources:
        return
    from abt.commands.dispatch_flags import validate_mock_sources_for_agent

    node_kinds = resolve_workflow_node_kinds(
        workflow,
        known_agents=set(manifest.agents),
        known_sources=set(manifest.sources),
        known_prompts=set(manifest.prompts),
    )
    known = {name for name, kind in node_kinds.items() if kind == "source"}
    try:
        validate_mock_sources_for_agent(mock_sources, agent_source_names=known)
    except ValueError as exc:
        raise RuntimeExecutionError(str(exc), code="E_CLI_USAGE", exit_code=2) from exc


def _entry_prompt(
    workflow: WorkflowResource,
    manifest: WritableManifest,
    nodes: tuple[str, ...],
    prompt_override: str | None,
    *,
    var_callable: VarCallable,
) -> str:
    """The prompt a node inherits when it composes no turn of its own.

    ``-p/--prompt`` wins (rendered through the same Jinja workflow a compiled prompt body gets,
    so ``{{ var(...) }}`` never reaches the model as raw Jinja); otherwise the
    nothing: an agent's task comes from its upstream nodes (prompt/source nodes or another
    agent's output). Nodes that declare their own ``prompts:``/``sources:`` never see this
    value — the own-turn resolver replaces it.

    Returns ``""`` when there is nothing to inherit, rather than inventing a user turn nobody
    asked for. A node reaching this branch acts purely on its predecessor's output, so
    :func:`~abt.infra.llm.prompt_builder.build_messages` promotes that upstream context to be
    the task itself. Fabricating a filler turn here instead is what produced a "context-only
    background" message followed by a content-free instruction — self-contradictory on every
    provider (Anthropic merges the two into one such turn; OpenAI just leaves a taskless second
    user message), and a real user-facing incident.
    """
    if prompt_override and prompt_override.strip():
        return render_prompt_override(prompt_override.strip(), var_callable=var_callable)
    return ""


def workflow_run_dir_for(run_id: str) -> Path:
    """The directory ``get_repos_root()`` puts this workflow run's clones under.

    Built from :func:`get_run_results_dir` — the *same* choke point
    ``get_repos_root()`` composes from — and deliberately NOT from
    ``run_results_dir_from_workspace(workspace or root)``. Those two agree only
    while ``AGENT_WORKSPACE_DIR`` is unset: ``get_run_results_dir()`` resolves via
    ``resolve_agent_workspace_dir()``, which prefers that env var over the project
    root. Deriving the in-flight registration from the project root instead would
    protect a directory in one tree while the clones landed in another, and the
    worker's retention sweep (which uses the env-var derivation too) would then
    delete a live workflow's checkout mid-run.

    Invariant, pinned by ``test_workflow_run_dir_matches_get_repos_root``:
    ``workflow_run_dir_for(run_id) == get_repos_root().parent`` whenever
    ``workflow_run_id_var`` is set to *run_id*.
    """
    from abt.infra.io.path_sanitize import safe_path_segment
    from abt.infra.io.workspace import get_run_results_dir

    return get_run_results_dir() / safe_path_segment(run_id)


def _preflight_workflow_agents(
    workflow_name: str,
    nodes: Sequence[str],
    manifest: WritableManifest,
    node_kinds: dict[str, str] | None = None,
) -> None:
    """Fail before a workflow starts if any node is absent or not compiled.

    Compile-time validation already proved these agents exist on disk. A miss here means the
    manifest is stale or came from a selective compile — catching it up front keeps `--dry-run`
    honest instead of reporting success for a node that would fail on execution.

    Source nodes are skipped; only agent-kind nodes are validated.
    """
    if node_kinds is None:
        node_kinds = {}

    # Filter to agent-kind nodes only (skip source nodes)
    agent_nodes = [n for n in nodes if node_kinds.get(n, "agent") == "agent"]

    missing = [n for n in agent_nodes if n not in manifest.agents]
    if missing:
        raise RuntimeExecutionError(
            f"Workflow {workflow_name!r} references agent(s) missing from the compiled manifest: {sorted(missing)}",
            code="E_UNKNOWN_AGENT",
            exit_code=1,
        )
    not_compiled = [n for n in agent_nodes if not manifest.agents[n].is_runnable]
    if not_compiled:
        raise RuntimeExecutionError(
            f"Workflow {workflow_name!r} references agent(s) that were not compiled: {sorted(not_compiled)}",
            code="E_AGENT_NOT_COMPILED",
            exit_code=1,
        )


async def run_workflow_dispatch(
    workflow: WorkflowResource,
    *,
    manifest: WritableManifest,
    project_root: str | Path,
    merged_template_vars: dict[str, str],
    providers_dir: Path | None,
    run_id: str,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    publish_profile_env: bool = True,
    workspace: str | None = None,
    context_file: str | None = None,
    prompt_override: str | None = None,
    mock_sources: dict[str, str] | None = None,
    skip_sources: bool = False,
    skip_retrievers: bool = False,
    skip_transformers: bool = False,
    skip_exposures: bool = False,
    expose_raw: str | None = None,
    exposure_plan: bool = False,
    final_response: bool = False,
    show_llm_output: bool = True,
    output_sink: RunOutputSink | None = None,
    checkpoint_backend: str | None = None,
    checkpoint_thread_id: str | None = None,
    checkpoint_ephemeral: bool = False,
    bypass_approvals: str | None = None,
    approval_thread_id: str | None = None,
    images: list | None = None,
    no_progress: bool = False,
) -> RunResult:
    """Execute *workflow* end to end and return the terminal path's rolled-up result."""
    # Captured before any other local exists so a queued prompt can re-enter the dispatch entry point.
    dispatch_kwargs = dict(locals())
    from abt import AgentBuildTool
    from abt.commands.dispatch_run.confirmation_wiring import (
        _build_workflow_confirmation_gate,
        _render_agent_approvals_raw,
    )
    from abt.commands.dispatch_run.node_lifecycle import _build_node_success_sink, _emit_final_output
    from abt.runtime.effective_config import resolve_workflow_tags_inherit
    from abt.runtime_context import get_profile

    # ``.absolute()`` (not ``.resolve()``): *project_root* may be a git-sync-managed symlink
    # that gets rotated/pruned mid-dispatch; ``AgentBuildTool``/``ProjectContext`` must
    # keep following the live symlink for the lifetime of this (potentially long) workflow run.
    root = Path(project_root).absolute()
    tags_inherit = resolve_workflow_tags_inherit(project_root=root)
    nodes = workflow_node_names(workflow)
    node_kinds = resolve_workflow_node_kinds(
        workflow,
        known_agents=set(manifest.agents),
        known_sources=set(manifest.sources),
        known_prompts=set(manifest.prompts),
        known_exposures=set(manifest.exposures),
    )
    _preflight_workflow_agents(workflow.name, nodes, manifest, node_kinds=node_kinds)
    _validate_mock_sources(workflow, manifest, mock_sources)

    pd = Path(profiles_dir).resolve() if profiles_dir else None
    # Also activates the project/profile for this thread.
    build_tool = AgentBuildTool(
        project_root=root,
        manifest=manifest,
        target=target,
        profiles_dir=pd,
        profile=profile,
        publish_profile_env=publish_profile_env,
    )
    active_profile = get_profile()
    var_callable = VarCallable(merged_template_vars)

    checkpoint_spec = resolve_checkpoint_spec(
        manifest,
        workflow.name,
        kind="workflow",
        cli_backend=checkpoint_backend,
        cli_thread_id=checkpoint_thread_id,
        ephemeral=checkpoint_ephemeral,
    )
    # The entry node's own ``approvals:`` configures the gate. Workflow-grain approvals
    # (one block per workflow) are not a thing yet.
    entry_node_name = resolve_workflow_entry_node(nodes, node_kinds)
    try:
        resolved_thread_id: str | None = resolve_thread_id(
            explicit=checkpoint_spec.thread_id,
            source_keys=[],
            agent_name=entry_node_name or workflow.name,
            backend=checkpoint_spec.backend,
        )
    except CheckpointConfigError:
        resolved_thread_id = checkpoint_spec.thread_id

    entry_agent = manifest.agents.get(entry_node_name) if entry_node_name else None
    entry_approvals = getattr(entry_agent, "approvals", None) if entry_agent is not None else None
    wf_approvals_raw = (
        _render_agent_approvals_raw(entry_approvals, var_callable=var_callable) if entry_approvals else None
    )
    project_approvals_raw = manifest.project_config.approvals or {}
    confirmation_gate, _gate_build = _build_workflow_confirmation_gate(
        workflow_name=workflow.name,
        agent_name=entry_node_name or workflow.name,
        wf_approvals_raw=wf_approvals_raw,
        project_approvals=project_approvals_raw,
        checkpoint_spec=checkpoint_spec,
        root=root,
        providers_dir=providers_dir,
        settings=get_settings(),
        bypass_approvals=bypass_approvals,
        approval_thread_id=approval_thread_id,
        resolved_checkpoint_thread_id=resolved_thread_id,
        output_sink=output_sink,
    )

    # Never ``None``: *root* is always a real path, so this resolves to
    # ``<workspace-or-project>/target/run_results`` — the base each node's own ``run_id``
    # subdirectory hangs off (same layout as ``abt run``).
    base_results_dir = run_results_dir_from_workspace(workspace or root)
    assert base_results_dir is not None

    # Approval resume: a re-dispatch on the same approval thread resumes the node that
    # paused — any node can, not only the entry — and replays the walk from the pause state saved
    # (in the checkpoint backend, next to the paused node's own state) when it paused, so
    # completed nodes stay done — including earlier loop iterations — and only what was left runs.
    from abt.commands.dispatch_run.pause_state import WorkflowPauseStore
    from abt.commands.dispatch_run.resume import (
        handle_paused_for_approval,
        maybe_run_resume_phase,
        should_run_resume_phase,
    )
    from abt.infra.io.workspace import workspace_dir_from_run_results_dir

    resumable = should_run_resume_phase(
        approval_mode=_gate_build.mode,
        approvals_enabled=_gate_build.approvals_enabled,
        checkpoint_backend=checkpoint_spec.backend,
        checkpoint_ephemeral=checkpoint_ephemeral,
    )
    pause_store = WorkflowPauseStore(
        spec=checkpoint_spec,
        workspace_dir=workspace_dir_from_run_results_dir(base_results_dir),
        approval_thread_id=_gate_build.approval_thread_id,
    )
    saved = None
    seed_results: list[tuple[str, RunResult]] | None = None
    if (
        resumable
        and _gate_build.store is not None
        and _gate_build.store.list_pending_for_thread(_gate_build.approval_thread_id)
    ):
        saved = await pause_store.load(workflow=workflow.name)
        if saved is None:
            raise RuntimeExecutionError(
                f"Workflow {workflow.name!r} has pending approval(s) on thread "
                f"{_gate_build.approval_thread_id!r} but no saved pause state in the "
                f"{checkpoint_spec.backend!r} checkpoint backend — cannot tell which node paused or "
                "where the walk stood. Was the checkpoint store reset, or did the thread pause under "
                "a different workflow?",
                code="E_WORKFLOW_RESUME_STATE_MISSING",
                exit_code=1,
            )
        resume_node = saved.paused_node
        node_checkpoint_spec = checkpoint_spec.model_copy(
            update={"thread_id": f"{resolved_thread_id}::{resume_node}" if resolved_thread_id else resume_node}
        )
        resume_result = await maybe_run_resume_phase(
            approval_thread_id=_gate_build.approval_thread_id,
            checkpoint_spec=node_checkpoint_spec,
            project_approvals=project_approvals_raw,
            wf_approvals_raw=wf_approvals_raw,
            manifest=manifest,
            project_root=root,
            selected=SelectedAgent(name=resume_node),
            target=target,
            profiles_dir=pd,
            active_profile=active_profile,
            publish_profile_env=publish_profile_env,
            workspace=workspace,
            wf_source_thread_keys=[],
            store=_gate_build.store,
            providers_dir=providers_dir,
        )
        if resume_result is not None:
            if resume_result.outcome in (ResumeOutcome.STILL_PENDING, ResumeOutcome.SKIPPED_LEASE_BUSY):
                for error in resume_result.errors:
                    print(f"  warning: {error}", file=sys.stderr)
                return handle_paused_for_approval(
                    store=_gate_build.store,
                    approval_thread_id=_gate_build.approval_thread_id,
                    resolved_resource=_gate_build.resolved_resource,
                    prompt=prompt_override,
                )
            if resume_result.resumed_count > 0:
                resumed_text = resume_result.resumed_output_texts[-1] if resume_result.resumed_output_texts else ""
                seed_results = [
                    *saved.completions,
                    (resume_node, RunResult(ok=True, text=resumed_text, agent_name=resume_node)),
                ]

    async def _record_pause(paused_node: str, completions: list[tuple[str, RunResult]]) -> None:
        if resumable:
            await pause_store.save(workflow=workflow.name, paused_node=paused_node, completions=completions)

    transform_capture: dict[str, str] = {}
    if skip_transformers:
        logger.info("--skip-transformers: agent-grain transformers will not run")
    node_sink = (
        None
        if skip_transformers
        else _build_node_success_sink(
            manifest=manifest,
            profile=active_profile,
            project_root=root,
            providers_dir=providers_dir,
            transform_capture=transform_capture,
        )
    )
    own_turn_resolver = build_agent_own_turn_resolver(
        manifest=manifest,
        profile=active_profile,
        var_callable=var_callable,
        project_root=root,
        providers_dir=providers_dir,
        dry_run=False,
        skip_retrievers=skip_retrievers,
    )
    source_node_fetcher = build_source_node_fetcher(
        manifest=manifest,
        profile=active_profile,
        var_callable=var_callable,
        providers_dir=providers_dir,
        skip_sources=skip_sources,
        mock_sources=mock_sources,
    )
    prompt_node_renderer = build_prompt_node_renderer(manifest=manifest)

    exposure_dispatch_fn: Any = None
    if skip_exposures:

        async def _skip_dispatch_exposure(exposure: Any, *, result: Any, **_kwargs: Any) -> None:
            return None

        exposure_dispatch_fn = _skip_dispatch_exposure
    elif exposure_plan:

        async def _record_dispatch_exposure(exposure: Any, *, result: Any, **_kwargs: Any) -> None:
            print(
                f"[exposure-plan] {result.agent_name} -> {exposure.name} "
                f"(recorded, not dispatched; run_id={result.run_id})"
            )

        exposure_dispatch_fn = _record_dispatch_exposure
    exposure_node_dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=active_profile,
        var_callable=var_callable,
        providers_dir=providers_dir,
        dispatch_exposure=exposure_dispatch_fn,
    )

    prompt = _entry_prompt(workflow, manifest, nodes, prompt_override, var_callable=var_callable)
    thread_context = Path(context_file).read_text(encoding="utf-8") if context_file else None

    progress_sink = output_sink
    owns_progress_sink = progress_sink is None
    if progress_sink is None:
        from abt.output.sink import create_default_run_output_sink

        progress_sink = create_default_run_output_sink(
            final_response=final_response,
            # Node text is streamed through NullRunOutputSink inside the executor (concurrent
            # frontiers would interleave); the terminal path's answer is printed once below.
            show_llm_output=False,
            no_progress=no_progress,
        )

    logger.info(
        "Dispatching workflow %s (%d node(s)) run_id=%s",
        workflow.name,
        len(nodes),
        run_id,
    )
    # Resolved before any contextvar is set: it can raise (an unset middleware env var), and nothing below is
    # unwound until the try.
    later_stages = downstream_agent_nodes(workflow, node_kinds=node_kinds)
    steering_thread_id = (
        resolved_thread_id
        if _workflow_declares_steering(manifest, nodes, node_kinds, root, downstream=later_stages)
        else None
    )
    sink_token = current_node_success_sink.set(node_sink)
    own_turn_token = current_agent_own_turn.set(own_turn_resolver)
    run_scopes = ExitStack()
    run_scopes.enter_context(run_contexts_scope(manifest))
    # One channel for the whole workflow: a message sent mid-run reaches every node that is running.
    run_scopes.enter_context(steering_scope(steering_thread_id))
    gate_token = None
    if confirmation_gate is not None:
        from abt.contracts.confirmation import current_confirmation_gate

        gate_token = current_confirmation_gate.set(confirmation_gate)
    from abt.infra.io.workspace import (
        register_active_run_dir,
        unregister_active_run_dir,
        workflow_run_id_var,
    )

    # Set once for the whole workflow run (not per node/iteration, unlike
    # agent_run_dir_var) so the git-tools repo worktree cache can key off "same
    # workflow run" and skip re-cloning repos a sibling/earlier iteration already
    # checked out, even though each node iteration still gets its own isolated
    # agent_run_dir.
    workflow_run_id_token = workflow_run_id_var.set(run_id)
    # get_repos_root() clones into <run_results>/<workflow_run_id>/repos/, which is
    # a sibling of the per-node run dirs and covered by none of their registrations.
    # Computed after workflow_run_id_var is set, from the same choke point
    # get_repos_root() uses — see workflow_run_dir_for().
    # Inside the try, because it can raise on an unwritable workspace: raising
    # between the contextvar sets above and the try would leak all four tokens.
    workflow_run_dir: Path | None = None
    try:
        workflow_run_dir = workflow_run_dir_for(run_id)
        register_active_run_dir(workflow_run_dir)
        with observe_workflow_phase("workflow", workflow_name=workflow.name, run_id=run_id):
            result = await execute_workflow(
                workflow,
                prompt,
                get_config=_workflow_config_getter(workflow, build_tool.get_config, downstream=later_stages),
                node_kinds=node_kinds,
                fetch_source_node=source_node_fetcher,
                render_prompt_node=prompt_node_renderer,
                dispatch_exposure_node=exposure_node_dispatcher,
                run_results_dir=base_results_dir,
                run_id=run_id,
                thread_context=thread_context,
                progress_sink=progress_sink,
                thread_id=resolved_thread_id,
                checkpoint_spec=checkpoint_spec,
                tags_inherit=tags_inherit,
                seed_results=seed_results,
                on_pause=_record_pause,
                images=images,
                source_collected_images=source_node_fetcher.collected_images,
            )
    finally:
        # The live progress table owns the terminal until stopped; left open it prints its last rows
        # after the answer and after any error the caller reports.
        if owns_progress_sink:
            progress_sink.stop_stream(None)
        if workflow_run_dir is not None:
            unregister_active_run_dir(workflow_run_dir)
        workflow_run_id_var.reset(workflow_run_id_token)
        if gate_token is not None:
            from abt.contracts.confirmation import current_confirmation_gate

            current_confirmation_gate.reset(gate_token)
        run_scopes.close()
        current_agent_own_turn.reset(own_turn_token)
        current_node_success_sink.reset(sink_token)

    if result.warning != "paused_for_approval":
        if saved is not None:
            await pause_store.clear()
    else:
        # The executor already halted the walk (execute.py) before any downstream node saw
        # the un-approved output, but nothing
        # has told the external gate (Slack/Jira) to actually post the batch yet — a workflow
        # node's own thread_id is suffixed with its node name (see execute.py's
        # ``node_thread_id``), so the workflow-level ``checkpoint_spec`` has to be re-pointed at
        # the paused node's own thread before resolving its pending interrupt.
        from abt.commands.dispatch_run.resume import handle_paused_for_approval, post_pending_batch_after_pause

        paused_node = result.agent_name or entry_node_name or ""
        paused_agent = manifest.agents.get(paused_node)
        if paused_agent is not None:
            node_checkpoint_spec = checkpoint_spec.model_copy(
                update={
                    "thread_id": f"{resolved_thread_id}::{paused_node}" if resolved_thread_id else paused_node,
                }
            )
            await post_pending_batch_after_pause(
                confirmation_gate=confirmation_gate,
                checkpoint_spec=node_checkpoint_spec,
                manifest=manifest,
                project_root=root,
                selected=paused_agent,
                target=target,
                profiles_dir=pd,
                active_profile=active_profile,
                publish_profile_env=publish_profile_env,
                workspace=workspace,
                wf_source_thread_keys=[],
            )
        return handle_paused_for_approval(
            store=_gate_build.store,
            approval_thread_id=_gate_build.approval_thread_id,
            resolved_resource=_gate_build.resolved_resource,
        )

    text = transform_capture.get(result.run_id, result.text) if result.run_id else result.text
    if result.ok and show_llm_output and not final_response and (text or "").strip():
        _emit_final_output(text, output_sink)
    if not result.ok:
        logger.warning("Workflow %s failed: %s", workflow.name, result.error)
    elif expose_raw and expose_raw.strip() and result.exposures_withheld:
        logger.info("Ad-hoc exposure not dispatched: %s", result.exposures_withheld)
    elif expose_raw and expose_raw.strip():
        await _dispatch_ad_hoc_exposure(
            expose_raw,
            replace(result, text=text),
            skip_exposures=skip_exposures,
            exposure_plan=exposure_plan,
            profile=active_profile,
            var_callable=var_callable,
            providers_dir=providers_dir,
        )
    if result.ok:
        await _replay_queued_prompts(
            workflow.name,
            dispatch_kwargs,
            store=_gate_build.store,
            approval_thread_id=_gate_build.approval_thread_id,
        )
    return result


async def _replay_queued_prompts(
    workflow_name: str,
    dispatch_kwargs: dict[str, Any],
    *,
    store: Any,
    approval_thread_id: str,
) -> None:
    """Re-dispatch each prompt queued while an approval was pending, one fresh run per prompt.

    Goes through :func:`run_manifest_workflow` so a replayed turn gets the same run lifecycle and
    run id scoping as any other dispatch.
    """
    from abt.commands.dispatch_run.coordinator import run_manifest_workflow
    from abt.commands.dispatch_run.resume import replay_queued_prompts
    from abt.infra.run_identity import format_run_id

    kwargs = {k: v for k, v in dispatch_kwargs.items() if k not in ("workflow", "run_id")}

    async def _redispatch(prompt: str) -> RunResult:
        # Images belong to the dispatch that carried them, not to a prompt queued by another one.
        result: RunResult = await run_manifest_workflow(
            workflow_name,
            **{
                **kwargs,
                "prompt_override": prompt,
                "images": None,
                "run_id": format_run_id(kind="dispatch", subject=workflow_name),
            },
        )
        return result

    await replay_queued_prompts(store=store, approval_thread_id=approval_thread_id, redispatch=_redispatch)


async def _dispatch_ad_hoc_exposure(
    expose_raw: str,
    result: RunResult,
    *,
    skip_exposures: bool,
    exposure_plan: bool,
    profile: Any,
    var_callable: VarCallable,
    providers_dir: Path | None,
) -> None:
    """``--expose type:value``: fire one ad-hoc exposure with the workflow's terminal result."""
    from abt.commands.dispatch_run.exposure_dispatch import dispatch_exposures, resolve_exposure_list

    if skip_exposures:
        logger.info("--skip-exposures: skipping ad-hoc exposure")
        return
    exposures = resolve_exposure_list(expose_raw, var_callable=var_callable)
    if exposure_plan:
        for exposure in exposures:
            print(f"[exposure-plan] {result.agent_name} -> {exposure.name} (recorded, not dispatched)")
        return
    with observe_workflow_phase("exposures", workflow_name=result.agent_name or "", run_id=result.run_id):
        await dispatch_exposures(
            exposures, result, active_profile=profile, var_callable=var_callable, providers_dir=providers_dir
        )
