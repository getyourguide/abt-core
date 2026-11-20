"""``run_manifest_workflow``: the one dispatch entry point (workflows only).

Every caller — ``abt dispatch``, :class:`~abt.runner.AbtRunner`/``abt watch``, ``abt chat``
and the SDK — enters here so ``run_lifecycle`` and run-id scoping are identical; the workflow
itself is executed by :func:`~abt.commands.dispatch_run.workflow_phase.run_workflow_dispatch`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.commands.dispatch_run.node_lifecycle import _with_run_lifecycle
from abt.contracts.sinks import RunOutputSink
from abt.contracts.types import RunResult
from abt.infra.run_identity import format_run_id, get_run_id
from abt.profiles.models import ProfileTarget

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


@_with_run_lifecycle
async def run_manifest_workflow(
    workflow_name: str,
    *,
    manifest: WritableManifest,
    project_root: str | Path,
    merged_template_vars: dict[str, str],
    providers_dir: Path | None,
    skip_sources: bool,
    context_file: str | None,
    target: str | None,
    profiles_dir: str | Path | None,
    workspace: str | None,
    final_response: bool,
    show_llm_output: bool,
    output_sink: RunOutputSink | None,
    skip_exposures: bool = False,
    skip_transformers: bool = False,
    skip_retrievers: bool = False,
    mock_sources: dict[str, str] | None = None,
    expose_raw: str | None = None,
    prompt_override: str | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    publish_profile_env: bool = True,
    checkpoint_backend: str | None = None,
    checkpoint_thread_id: str | None = None,
    checkpoint_ephemeral: bool = False,
    bypass_approvals: str | None = None,
    approval_thread_id: str | None = None,
    run_id: str | None = None,
    exposure_plan: bool = False,
    images: list | None = None,
    no_progress: bool = False,
) -> RunResult:
    """Run the ``workflows/*.yaml`` workflow *workflow_name* from *manifest*.

    ``abt dispatch`` is workflows-only: an agent name (or anything else) is rejected with the
    same redirect error :func:`~abt.selector.resolve_workflow_selection` gives the CLI.
    """
    from abt.commands.dispatch_run.workflow_phase import run_workflow_dispatch

    return await run_workflow_dispatch(
        manifest.workflows[workflow_name],
        manifest=manifest,
        project_root=project_root,
        merged_template_vars=merged_template_vars,
        providers_dir=providers_dir,
        run_id=run_id or get_run_id() or format_run_id(kind="dispatch", subject=workflow_name),
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        publish_profile_env=publish_profile_env,
        workspace=workspace,
        context_file=context_file,
        prompt_override=prompt_override,
        mock_sources=mock_sources,
        skip_sources=skip_sources,
        skip_retrievers=skip_retrievers,
        skip_transformers=skip_transformers,
        skip_exposures=skip_exposures,
        expose_raw=expose_raw,
        exposure_plan=exposure_plan,
        final_response=final_response,
        show_llm_output=show_llm_output,
        output_sink=output_sink,
        checkpoint_backend=checkpoint_backend,
        checkpoint_thread_id=checkpoint_thread_id,
        checkpoint_ephemeral=checkpoint_ephemeral,
        bypass_approvals=bypass_approvals,
        approval_thread_id=approval_thread_id,
        images=images,
        no_progress=no_progress,
    )
