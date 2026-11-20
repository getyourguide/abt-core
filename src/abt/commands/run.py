"""Run one agent (shared CLI + SDK)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt import AgentBuildTool
from abt.checkpoint import CheckpointSpec
from abt.contracts.confirmation import ConfirmationDecision, ConfirmationRequest
from abt.contracts.sinks import RunOutputSink
from abt.core.orchestrator import RunResult
from abt.infra.io.workspace import run_results_dir_from_workspace
from abt.output.sink import create_default_run_output_sink
from abt.profiles.models import ProfileTarget
from abt.runtime.effective_config import (
    GuardrailContext,
    get_guardrail_context,
    guardrail_context_scope,
)
from abt.selector import SelectedAgent

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


class CliConfirmationGate:
    """TTY confirmation gate using :func:`click.confirm` in a thread executor.

    Pass ``sink`` so the gate can call ``on_confirmation_request`` / ``on_confirmation_resolved``
    before and after prompting — this lets :class:`~abt.output.sink.RichProgressSink`
    stop its spinner before the prompt takes over the terminal.

    Pass ``auto_approve=True`` (``--yes`` flag) to approve every gated tool call without
    prompting, while still firing the sink callbacks so progress reporting stays coherent.
    """

    def __init__(self, *, sink: RunOutputSink | None = None, auto_approve: bool = False) -> None:
        self._sink = sink
        self._auto_approve = auto_approve

    async def request(self, req: ConfirmationRequest) -> ConfirmationDecision:
        import click

        if self._sink is not None:
            self._sink.on_confirmation_request(req)

        if self._auto_approve:
            self.notify_resolved(req.request_id, approved=True)
            return ConfirmationDecision(approved=True, reason="--yes flag")

        args_str = ", ".join(f"{k}={v!r}" for k, v in (req.tool_args or {}).items())
        call_str = f"{req.tool_name}({args_str})" if args_str else req.tool_name
        prompt = f"Approve {call_str}?"
        loop = asyncio.get_running_loop()
        approved = await loop.run_in_executor(None, lambda: click.confirm(prompt, default=False))
        self.notify_resolved(req.request_id, approved=approved)
        return ConfirmationDecision(approved=approved)

    def notify_resolved(self, request_id: str, approved: bool) -> None:
        """Called by the middleware when ``asyncio.wait_for`` times out.

        ``request()`` is cancelled before it can emit ``on_confirmation_resolved``,
        so the middleware calls this to print the timeout outcome on the terminal.
        Note: the executor thread running ``click.confirm`` is not cancellable and
        will continue blocking on stdin until the user types something or the process
        exits — this is a known limitation of thread-based I/O with asyncio timeouts.
        """
        if self._sink is not None:
            self._sink.on_confirmation_resolved(request_id, approved=approved)


async def run_project(
    selected: SelectedAgent,
    prompt: str,
    context_file: str | None,
    project_root: str | Path,
    *,
    manifest: WritableManifest,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    workspace: str | None = None,
    final_response: bool = False,
    show_llm_output: bool = True,
    output_sink: RunOutputSink | None = None,
    factory: AgentBuildTool | None = None,
    publish_profile_env: bool = True,
    auto_approve_tools: bool = False,
    checkpoint_spec: CheckpointSpec | None = None,
    run_id: str | None = None,
    images: list | None = None,
) -> RunResult:
    """Run the selected agent with *prompt* (already resolved if needed)."""
    build_tool = factory
    if build_tool is None:
        pd = Path(profiles_dir).resolve() if profiles_dir else None
        build_tool = AgentBuildTool(
            project_root=project_root,
            manifest=manifest,
            target=target,
            profiles_dir=pd,
            profile=profile,
            publish_profile_env=publish_profile_env,
        )
    thread_context = Path(context_file).read_text(encoding="utf-8") if context_file else None
    run_results_dir = run_results_dir_from_workspace(workspace)
    sink = output_sink or create_default_run_output_sink(
        final_response=final_response,
        show_llm_output=show_llm_output,
    )
    # ``abt run`` is the interactive / SDK entrypoint. When we have a TTY
    # (or ``--yes``), prefer the CLI confirmation gate so the operator can
    # approve at the terminal. Routing interactive runs through the
    # approvals factory is unsafe: with the default ``memory`` checkpoint
    # backend + ``approvals.enabled=true`` the factory returns an
    # ``AutoDenyGate`` (fail-closed safety for ``abt dispatch``), which
    # would silently deny every confirmation-required tool in an
    # interactive session where the user is standing right there.
    #
    # For non-TTY ``abt run`` calls (SDK, pipes) we fall through to the
    # approvals factory so CI/automation still honors ``--bypass-approvals``
    # env flags and the default-resource config.
    is_tty = sys.stdin.isatty()
    confirmation_gate: Any
    if is_tty or auto_approve_tools:
        confirmation_gate = CliConfirmationGate(sink=sink, auto_approve=auto_approve_tools)
    else:
        # Non-TTY ``abt run`` (SDK call, pipe, CI). We intentionally do NOT
        # subscribe to workflow-level ``approvals:`` blocks here — that
        # contract belongs to ``abt dispatch``, which owns the resume /
        # persistent-checkpoint loop required to actually wait on an
        # external decider. Passing ``workflow_approvals_raw=None`` sets
        # ``workflow_opted_in=False`` inside ``build_confirmation_gate``,
        # so in ``NORMAL`` mode the factory returns ``gate=None`` (the
        # tools then follow ``on_missing_gate``, deny by default).
        # ``ABT_BYPASS_APPROVALS`` and project-wide bypass flags still take
        # effect because bypass modes resolve before the opt-in check. If a workflow declares
        # ``approvals:`` and needs it honored, run it via ``abt dispatch``.
        from abt.infra.approvals.gate_factory import build_confirmation_gate
        from abt.infra.config.settings import get_settings as _get_settings

        _settings = _get_settings()
        from abt.project import ProjectContext

        _proj_approvals = manifest.project_config.approvals
        _providers_dir = ProjectContext.from_root(Path(project_root)).providers_dir

        _build = build_confirmation_gate(
            workflow_name=selected.name,
            workflow_approvals_raw=None,  # see block comment above
            project_approvals_raw=_proj_approvals,
            checkpoint_backend=(checkpoint_spec.backend if checkpoint_spec is not None else "memory"),
            checkpoint_thread_id=(checkpoint_spec.thread_id if checkpoint_spec is not None else None),
            project_root=project_root,
            providers_dir=_providers_dir,
            approvals_enabled_env=_settings.approvals_enabled,
            approvals_default_env=_settings.approvals_default,
            bypass_env=_settings.bypass_approvals,
            cli_bypass=None,
            cli_thread_id=None,
        )
        confirmation_gate = _build.gate  # None: gated tools follow their on_missing_gate policy (deny by default)
    from contextlib import nullcontext

    active_ctx = get_guardrail_context()
    if active_ctx is None:
        scope = guardrail_context_scope(GuardrailContext(agent_name=selected.name))
    else:
        scope = nullcontext()

    with scope:
        return await build_tool.run_by_name(
            selected.name,
            prompt,
            thread_context=thread_context,
            output_sink=sink,
            run_results_dir=run_results_dir,
            confirmation_gate=confirmation_gate,
            checkpoint_spec=checkpoint_spec,
            run_id=run_id,
            images=images,
        )


async def run_project_invocation(
    selected: SelectedAgent,
    prompt: str,
    context_file: str | None,
    project_root: str | Path,
    *,
    manifest: WritableManifest,
    target: str | None = None,
    cli_args: list[str] | None = None,
    fail_on_handler_error: bool | None = None,
    run_id: str | None = None,
    **run_kwargs: Any,
) -> RunResult:
    """Invocation-scoped :func:`run_project`: fires ``run_lifecycle`` exactly once.

    This is the single choke point for ``config.handlers.run_lifecycle`` on the
    agent-run path — CLI (``abt run``), :class:`~abt.runner.AbtRunner`, and the
    SDK all enter here so audit handlers see every invocation. ``on_start``
    fires before the model is touched so handlers can veto the run
    (``fail_fast`` → raised AbtError); ``on_end`` fires in ``finally`` and
    never raises. Callers that run agents *inside* a larger invocation
    (workflow coordinator) must call :func:`run_project`
    directly — lifecycle is per-invocation, not per-agent.
    """
    from abt.commands._run_lifecycle import run_lifecycle_scope
    from abt.infra.run_identity import format_run_id

    async with run_lifecycle_scope(
        manifest=manifest,
        run_id=run_id or format_run_id(kind="run", subject=selected.name),
        target_profile=target or "",
        fail_fast_cli=fail_on_handler_error,
        cli_args=cli_args,
    ) as lifecycle:
        lifecycle.result = await run_project(
            selected,
            prompt,
            context_file,
            project_root,
            manifest=manifest,
            target=target,
            run_id=lifecycle.run_id,
            **run_kwargs,
        )
        return lifecycle.result
