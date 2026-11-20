"""Synchronous bootstrap preparation for :class:`~abt.runner.core.AbtRunner` ``run`` / ``test``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from abt.artifacts import WritableManifest
from abt.exceptions import RuntimeExecutionError
from abt.runner.cli_args import RunnerInvokeOptions
from abt.runner.stateless_prep import _bootstrap_for_opts
from abt.selector import (
    SelectedAgent,
    resolve_selection,
    resolve_workflow_selection,
    select_from_manifest,
    workflow_selector,
)


@dataclass(frozen=True, slots=True)
class _RunPrep:
    """Result of sync bootstrap for ``run`` (executed in a worker thread when a loop is running)."""

    root: Path
    manifest: WritableManifest
    run_results_dir: Path
    merged_template_vars: dict[str, str]
    exec_workspace: str | None = None
    providers_dir: Path | None = None
    selected: SelectedAgent | None = None
    runtime_manifest: WritableManifest | None = None
    resolved_prompt: str | None = None


@dataclass(frozen=True, slots=True)
class _TestPrep:
    project_root: str
    manifest: WritableManifest
    runtime_manifest: WritableManifest
    agent_names: list[str] | None
    test_name: str | None = None


@dataclass(frozen=True, slots=True)
class _DispatchPrep:
    """Bootstrap result for ``abt dispatch`` / :meth:`AbtRunner._cmd_dispatch`."""

    root: Path
    manifest: WritableManifest
    merged_template_vars: dict[str, str]
    providers_dir: Path | None
    workflow_name: str
    prompt_override: str | None
    run_results_dir: Path
    exec_workspace: str | None = None


def _sync_prepare_run(
    opts: RunnerInvokeOptions,
    manifest_override: WritableManifest | None,
) -> _RunPrep:
    sel = (opts.select or "").strip()
    if not sel:
        raise ValueError("run requires an agent name.")
    # ``-p``/``--prompt`` is optional when the entry agent
    # composes its own turn from ``prompts:``/``sources:`` — resolved once the manifest is
    # available, in ``resolve_agent_prompt_for_run`` below (``E_CLI_USAGE`` if it can't).
    text = (opts.prompt or "").strip()
    #: a bare name always compiles/runs its full closure —
    # there is no ``--only`` isolation escape hatch left.
    compile_sel = sel
    # ``abt run`` is agent-only now. ``workflows/*.yaml`` is read straight off disk here
    # (cheap, no manifest needed) purely to tell "sel is a pure workflow name" apart from
    # "sel is genuinely unknown" below — the selective compile below still runs sel as an agent
    # selector either way (no extra compile), so a name that happens to be BOTH an agent and a
    # workflow still runs as the agent (``abt run`` prefers the agent — the mirror of dispatch
    # preferring the workflow on the same collision, design-reference.md "Corrections from review").
    # That holds structurally, not by precedence: a *bare* compile selector is always an agent
    # selector; only the explicit ``workflow:`` sigil ``_sync_prepare_dispatch`` threads selects
    # a workflow closure (``abt.selector.WORKFLOW_SELECTOR_PREFIX``).
    is_workflow = sel in _workflow_names(Path(opts.project_root))
    try:
        with _bootstrap_for_opts(
            opts,
            manifest_override=manifest_override,
            compile_selector=compile_sel,
            compile_prompt_stem=text or None,
            stateless_entry=("agent", sel),
            execute=True,
        ) as bootstrap:
            from abt.commands.invocation_prep import resolve_agent_prompt_for_run

            manifest = bootstrap.manifest
            rrdir = bootstrap.project_ctx.run_results_dir
            merged = dict(bootstrap.merged_template_vars)
            pd = bootstrap.project_ctx.providers_dir
            selected = resolve_selection(manifest, sel)
            # The one prompt resolution for ``abt run``, ``AbtRunner`` and the SDK.
            resolved_prompt = resolve_agent_prompt_for_run(
                manifest=manifest,
                selected=selected,
                prompt=text,
                merged_template_vars=merged,
                prompt_as_literal=opts.prompt_as_literal,
            )
            return _RunPrep(
                bootstrap.root,
                manifest,
                rrdir,
                merged_template_vars=merged,
                exec_workspace=str(bootstrap.project_ctx.workspace),
                providers_dir=pd,
                selected=selected,
                runtime_manifest=manifest,
                resolved_prompt=resolved_prompt,
            )
    except ValueError as exc:
        # sel isn't a valid agent selector (raised deep inside the selective compile, before
        # any manifest exists) — if it IS a declared workflow name, that's the actual reason,
        # so redirect to `abt dispatch` instead of surfacing the raw "unknown agent" error.
        if is_workflow and "Unknown agent in selector" in str(exc):
            raise ValueError(
                f"{sel!r} is a workflow, not an agent. `abt run` only accepts agent names — "
                f"use `abt dispatch -s {sel}` to run it."
            ) from exc
        raise


def _sync_prepare_test(
    opts: RunnerInvokeOptions,
    manifest_override: WritableManifest | None,
) -> _TestPrep:
    only_agent = (opts.only_agent or "").strip()
    sel = (opts.select or "").strip()
    if only_agent and sel:
        raise ValueError("Specify either --only-agent or -s/--select for test, not both.")
    # ``--only-agent`` scopes the compile to that one agent (bare name; compile now always
    # widens to the full closure; harmless here since the actual test run
    # below still filters down to exactly ``[only_agent]``).
    compile_sel = only_agent if only_agent else (sel or None)
    with _bootstrap_for_opts(
        opts,
        manifest_override=manifest_override,
        compile_selector=compile_sel,
    ) as bootstrap:
        manifest = bootstrap.manifest
        selected_names: list[str] | None = None
        runtime_manifest = manifest
        if only_agent:
            if only_agent not in manifest.agents:
                known = ", ".join(sorted(manifest.agents)) or "(none)"
                raise RuntimeExecutionError(
                    f"unknown agent {only_agent!r}. Known agents: {known}",
                    code="E_UNKNOWN_AGENT",
                    exit_code=1,
                )
            selected_names = [only_agent]
        elif sel:
            #: a bare name is the whole story — test just
            # that one agent, no upstream closure expansion.
            sa = select_from_manifest(manifest, sel)
            selected_names = [sa.name]
        tn = (opts.test_name or "").strip() or None
        return _TestPrep(
            str(bootstrap.root),
            manifest,
            runtime_manifest,
            selected_names,
            test_name=tn,
        )


def _workflow_names(project_root: Path) -> set[str]:
    """Workflow names declared under ``<project_root>/workflows/`` (``{}`` when absent).

    Deliberately the raw scan, not the validated IR: this only answers "is this name a
    workflow?" to pick the compile selector. Real validation (``E_WORKFLOW_*``) happens inside
    the compile itself, so a malformed file still fails there with its proper error.
    """
    from abt.project import ProjectContext
    from abt.workflows import discover_workflow_names

    try:
        workflows_dir = ProjectContext.from_root(project_root).workflows_dir
        return discover_workflow_names(workflows_dir, project_root=project_root)
    except Exception:
        return set()


def _sync_prepare_dispatch(
    opts: RunnerInvokeOptions,
    manifest_override: WritableManifest | None,
) -> _DispatchPrep:
    wf = (opts.select or "").strip()
    if not wf:
        raise ValueError("dispatch requires a workflow name.")
    raw_override = (opts.prompt or "").strip()
    prompt_override = raw_override if raw_override else None
    # ``workflows/*.yaml`` is read straight off disk here (cheap, no manifest needed) to tell a
    # genuine workflow name from a genuinely unknown one, so the error below can name the right
    # namespace — and to pick which selector grammar *wf* is threaded through as.
    #
    # A declared workflow goes through as the explicit ``workflow:<wf>`` sigil: it resolves to
    # the union of the workflow's nodes' closures (``phase_selective``), so every node still
    # survives the compile while MCP/credential validation stays scoped to what the workflow
    # actually references instead of every source in the project. The sigil is
    # what makes "dispatch prefers the workflow" explicit rather than a hidden precedence rule:
    # a name that is BOTH an agent and a workflow compiles the workflow here while
    # ``abt run -s <wf>`` still compiles the agent (``_sync_prepare_run`` threads the bare name),
    # and the two also get distinct partial-parse cache keys.
    #
    # A name that is *not* a declared workflow stays a bare agent selector, so the selective
    # compile raises the "Unknown agent in selector" the ``except ValueError`` below rewrites.
    is_workflow = wf in _workflow_names(Path(opts.project_root))
    compile_sel = workflow_selector(wf) if is_workflow else wf
    try:
        # The workflow-scoped compile above narrows the manifest to what this dispatch
        # actually needs; that narrowed view must stay in memory only and never
        # overwrite the project's shared target/manifest.json, which `abt publish` / `abt docs serve`
        # read without recompiling.
        with _bootstrap_for_opts(
            opts,
            manifest_override=manifest_override,
            compile_selector=compile_sel,
            stateless_entry=("workflow", wf) if is_workflow else ("agent", wf),
            write_manifest_artifact=False,
            execute=True,
        ) as bootstrap:
            manifest = bootstrap.manifest
            workflow = resolve_workflow_selection(manifest, wf)
            return _DispatchPrep(
                bootstrap.root,
                manifest,
                dict(bootstrap.merged_template_vars),
                bootstrap.project_ctx.providers_dir,
                workflow_name=workflow.name,
                prompt_override=prompt_override,
                run_results_dir=bootstrap.project_ctx.run_results_dir,
                exec_workspace=str(bootstrap.project_ctx.workspace),
            )
    except ValueError as exc:
        # wf isn't a declared workflow name and the scoped agent-selector compile above
        # couldn't find it as an agent either (raised deep inside the selective compile,
        # before any manifest exists) — genuinely unknown in both namespaces.
        if not is_workflow and "Unknown agent in selector" in str(exc):
            known = ", ".join(sorted(_workflow_names(Path(opts.project_root)))) or "(none)"
            raise ValueError(f"unknown workflow {wf!r}. Known workflows: {known}") from exc
        raise
