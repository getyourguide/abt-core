"""Approval resume phase glue at the workflow dispatch boundary."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.commands.dispatch_run.types import WorkflowOutcome
from abt.infra.approvals.models import ApprovalMode
from abt.infra.approvals.resume import ResumePhaseResult
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.contracts.types import RunResult

logger = get_logger(__name__)


def should_run_resume_phase(
    *,
    approval_mode: ApprovalMode,
    approvals_enabled: bool,
    checkpoint_backend: str,
    checkpoint_ephemeral: bool,
) -> bool:
    return (
        approval_mode == ApprovalMode.NORMAL
        and approvals_enabled
        and checkpoint_backend != "memory"
        and not checkpoint_ephemeral
    )


async def maybe_run_resume_phase(
    *,
    approval_thread_id: str,
    checkpoint_spec: Any,
    project_approvals: dict[str, Any],
    wf_approvals_raw: dict[str, Any] | None,
    manifest: Any,
    project_root: Any,
    selected: Any,
    target: str | None,
    profiles_dir: Any,
    active_profile: Any,
    publish_profile_env: bool,
    workspace: str | None,
    wf_source_thread_keys: list[str] | None,
    store: Any,
    providers_dir: Path | None,
) -> ResumePhaseResult | None:
    """Run the approval resume phase if there are pending approvals for *approval_thread_id*.

    Returns :class:`~abt.infra.approvals.resume.ResumePhaseResult` or ``None``.
    This is a best-effort helper; callers catch and log any exceptions.

    *store* must be the same :class:`~abt.infra.approvals.store.ApprovalStore`
    instance built by :func:`~abt.infra.approvals.gate_factory.build_confirmation_gate`
    so lease state and pending rows stay consistent with the active gate.
    """
    from abt.infra.approvals.resource import resolve_approval_resource_by_name
    from abt.infra.approvals.resume import run_resume_phase

    if store is None:
        return None
    pending = store.list_pending_for_thread(approval_thread_id)
    if not pending:
        return None

    logger.info(
        "[approvals] %d pending approval(s) found for thread_id=%r; polling...",
        len(pending),
        approval_thread_id,
    )

    resource_map: dict[str, Any] = {}
    seen_names: set[str] = set()
    for row in pending:
        rn = row.resource_name
        if not rn or rn in seen_names:
            continue
        seen_names.add(rn)
        try:
            resolved = resolve_approval_resource_by_name(
                rn,
                project_approvals=project_approvals,
                workflow_approvals=wf_approvals_raw,
                providers_dir=providers_dir,
            )
            if resolved.adapter_cls is not None:
                resource_map[rn] = resolved
        except Exception as exc:
            logger.warning("[approvals] resume phase: could not resolve resource %r: %s", rn, exc)

    if not resource_map:
        logger.info("[approvals] resume phase: no resolvable resources for pending approvals.")
        return None

    from abt import AgentBuildTool
    from abt.core.orchestrator import build_agent_for_resume
    from abt.infra.io.workspace import (
        get_run_results_dir,
        run_results_dir_from_workspace,
    )

    run_results_dir_path = run_results_dir_from_workspace(workspace) or get_run_results_dir()
    pd = Path(profiles_dir).resolve() if profiles_dir else None

    build_tool = AgentBuildTool(
        project_root=project_root,
        manifest=manifest,
        target=target,
        profiles_dir=pd,
        profile=active_profile,
        publish_profile_env=publish_profile_env,
    )
    config = await build_tool.get_config(selected.name, run_results_dir=run_results_dir_path)

    async with build_agent_for_resume(
        config,
        run_results_dir=run_results_dir_path,
        checkpoint_spec=checkpoint_spec,
        thread_id=checkpoint_spec.thread_id,
        source_thread_keys=wf_source_thread_keys,
    ) as (agent, run_thread_id, backend_extras):
        return await run_resume_phase(
            thread_id=approval_thread_id,
            agent=agent,
            store=store,
            resource_by_name=resource_map,
            checkpoint_configurable={"thread_id": run_thread_id, **backend_extras},
            manifest=manifest,
        )


def paused_run_result() -> RunResult:
    from abt.contracts.types import RunResult

    return RunResult(ok=True, text="", warning=WorkflowOutcome.PAUSED.value)


async def post_pending_batch_after_pause(
    *,
    confirmation_gate: Any,
    checkpoint_spec: Any,
    manifest: Any,
    project_root: Any,
    selected: Any,
    target: str | None,
    profiles_dir: Any,
    active_profile: Any,
    publish_profile_env: bool,
    workspace: str | None,
    wf_source_thread_keys: list[str] | None,
) -> None:
    """Post a freshly-paused HITL batch's members to their external provider.

    No-op unless *confirmation_gate* is an ``ExternalApprovalGate`` (Slack/Jira)
    — CLI TTY, serve-API SSE, and bypass gates already resolved the
    interrupt in-process (see :mod:`abt.infra.approvals.resolve_interactive`).

    Builds a fresh compiled agent on the same persisted checkpoint
    (:func:`~abt.core.orchestrator.build_agent_for_resume`) rather than reusing
    the original in-process object — ``aget_state``/``Command(resume=...)``
    only need the checkpointer + thread_id to match, not object identity.
    """
    from abt.infra.approvals.gate import ExternalApprovalGate

    if not isinstance(confirmation_gate, ExternalApprovalGate):
        return

    from pathlib import Path

    from abt import AgentBuildTool
    from abt.core.orchestrator import build_agent_for_resume
    from abt.infra.approvals.gate import extract_pending_batch
    from abt.infra.io.workspace import get_run_results_dir, run_results_dir_from_workspace

    run_results_dir_path = run_results_dir_from_workspace(workspace) or get_run_results_dir()
    pd = Path(profiles_dir).resolve() if profiles_dir else None
    build_tool = AgentBuildTool(
        project_root=project_root,
        manifest=manifest,
        target=target,
        profiles_dir=pd,
        profile=active_profile,
        publish_profile_env=publish_profile_env,
    )
    config = await build_tool.get_config(selected.name, run_results_dir=run_results_dir_path)

    async with build_agent_for_resume(
        config,
        run_results_dir=run_results_dir_path,
        checkpoint_spec=checkpoint_spec,
        thread_id=checkpoint_spec.thread_id,
        source_thread_keys=wf_source_thread_keys,
    ) as (agent, run_thread_id, backend_extras):
        checkpoint_configurable = {"thread_id": run_thread_id, **backend_extras}
        interrupt_on_names = getattr(agent, "_abt_interrupt_on_names", None) or frozenset()
        batch = await extract_pending_batch(
            agent, checkpoint_configurable=checkpoint_configurable, interrupt_on_names=interrupt_on_names
        )
        if batch is None:
            return  # nothing live to post — a racing dispatch already handled it

        all_posted = await confirmation_gate.post_batch(batch)
        if not all_posted:
            from langchain.agents.middleware.human_in_the_loop import HITLResponse, RejectDecision
            from langgraph.types import Command

            logger.error(
                "[approvals] interrupt_id=%r: one or more members failed to post; "
                "auto-denying the whole batch and resuming now.",
                batch.interrupt_id,
            )
            decisions = [RejectDecision(type="reject", message="approval_infra_failed") for _ in batch.members]
            async for _ in agent.astream(
                Command(resume=HITLResponse(decisions=decisions)),
                config={"configurable": checkpoint_configurable},
                stream_mode=["updates"],
            ):
                pass


def queue_prompt_for_paused_thread(*, store: Any, approval_thread_id: str, prompt: str) -> bool:
    """Save *prompt* for replay once the thread's pending approval resolves.

    Returns ``False`` when the backend has no :class:`PendingPromptQueue` capability, so the
    caller can tell the sender nothing was saved.
    """
    from abt.infra.approvals.store import PendingPromptQueue

    if not isinstance(store, PendingPromptQueue):
        return False
    store.enqueue_pending_prompt(approval_thread_id, prompt)
    return True


async def replay_queued_prompts(
    *,
    store: Any,
    approval_thread_id: str,
    redispatch: Callable[[str], Awaitable[RunResult]],
) -> None:
    """Run every prompt queued during a pending approval as its own turn, oldest first.

    A prompt whose replay fails (raises or returns ``ok=False``) goes back on the queue, as do the
    ones not yet replayed when it raises, so a failure never turns into a dropped message. A failing
    prompt does not hold back the healthy ones behind it. A replay that pauses again re-queues the
    remaining prompts through the normal paused-thread path.
    """
    from abt.infra.approvals.store import PendingPromptQueue

    if not isinstance(store, PendingPromptQueue):
        return
    queued = store.drain_pending_prompts(approval_thread_id)
    failed: list[Any] = []
    for index, item in enumerate(queued):
        logger.info(
            "[approvals] replaying queued prompt %d/%d for thread_id=%r", index + 1, len(queued), item.thread_id
        )
        try:
            result = await redispatch(item.prompt)
        except BaseException:
            _requeue(store, [*failed, *queued[index:]])
            raise
        if not result.ok:
            failed.append(item)
    if failed:
        _requeue(store, failed)
        print(
            f"  {len(failed)} queued prompt(s) failed to run and stay queued until the next successful dispatch",
            file=sys.stderr,
        )


def _requeue(store: Any, prompts: list[Any]) -> None:
    for prompt in prompts:
        store.enqueue_pending_prompt(prompt.thread_id, prompt.prompt, prompt.metadata)


def handle_paused_for_approval(
    *,
    store: Any,
    approval_thread_id: str,
    resolved_resource: Any,
    prompt: str | None = None,
) -> RunResult:
    """Report the pending approvals; save *prompt* (one that arrived on the paused thread) for replay."""
    _pending = store.list_pending_for_thread(approval_thread_id) if store is not None else []
    resource_label = resolved_resource.name if resolved_resource is not None else ""
    _pending_count = len(_pending)
    print(
        f"\nworkflow paused: {_pending_count} approval(s) pending"
        + (f" in {resource_label}" if resource_label else ""),
        file=sys.stderr,
    )
    for _p in _pending:
        print(
            f"  approval_id: {_p.approval_id}  tool: {_p.tool_name}  resource: {_p.resource_name}",
            file=sys.stderr,
        )
    if prompt is not None and prompt.strip():
        if queue_prompt_for_paused_thread(store=store, approval_thread_id=approval_thread_id, prompt=prompt):
            print("  your prompt was queued and will run once the pending approval resolves", file=sys.stderr)
        else:
            print(
                "  your prompt was not persisted; resolve the pending approval and re-dispatch",
                file=sys.stderr,
            )
    return paused_run_result()
