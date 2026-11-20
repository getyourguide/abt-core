"""Programmatic SDK wrappers for the main abt CLI operations.

Mirrors ``abt compile / create / run / dispatch / test`` as stable Python callables.
All heavy imports are deferred to keep ``import abt.sdk`` cheap.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.infra.env import load_dot_env as _load_dot_env

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.commands.discover import DiscoverMatch
    from abt.commands.routing import RoutingDecision
    from abt.commands.scaffold import ScaffoldResult
    from abt.contracts.sinks import RunOutputSink
    from abt.contracts.types import RunResult
    from abt.profiles.models import ProfileTarget
    from abt.testing.models import TestCaseResult


def _ensure_manifest(
    manifest: WritableManifest | None,
    project_root: str | Path,
    target: str | None,
    profiles_dir: str | Path | None,
    profile: Any,
    *,
    selector: str | None = None,
) -> WritableManifest:
    """Compile when *manifest* is omitted, narrowed to *selector* when given.

    *selector* mirrors the CLI's ``-s``/``-w`` narrowing (see ``run``/``dispatch``
    below) — passing it means compile only resolves this agent/workflow's own
    closure, and credential/MCP-source validation scopes to it too, instead of
    the whole project.
    """
    if manifest is not None:
        return manifest
    return compile(project_root, target=target, profiles_dir=profiles_dir, profile=profile, selector=selector)


def compile(
    project_root: str | Path = ".",
    *,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None = None,
    selector: str | None = None,
    live: bool = False,
    stateless: bool = False,
    write_manifest_file: bool = True,
    load_dot_env: bool = False,
) -> WritableManifest:
    """Compile the project and return the manifest. Equivalent to ``abt compile``.

    Pass ``live=True`` to also start MCP servers, fail on a failed external-context or remote-skill fetch and
    include ``test_suites`` in the manifest (equivalent to ``--live``).
    """
    from abt.commands.compile import compile_project

    if load_dot_env:
        _load_dot_env(project_root)
    return compile_project(
        project_root,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        cli_vars=cli_vars,
        compile_selector=selector,
        live=live,
        stateless=stateless,
        write_manifest_file=write_manifest_file,
    )


async def _invoke_runner(
    command: str,
    project_root: str | Path,
    *,
    manifest: WritableManifest | None,
    load_dot_env: bool,
    **kwargs: Any,
) -> Any:
    """Run one command through :class:`~abt.runner.AbtRunner` — the same preparation (compile
    scope, vars, prompt resolution, profile activation) and execution path as the CLI.

    Raises whatever the command raised instead of wrapping it in an ``AbtRunnerResult``.
    """
    from abt.runner import AbtRunner

    runner = AbtRunner(project_root=project_root, manifest=manifest, load_dot_env=load_dot_env, configure_logging=False)
    res = await runner.ainvoke([command], **kwargs)
    if res.exception is not None:
        raise res.exception
    return res.result


async def run(
    agent: str,
    prompt: str,
    project_root: str | Path = ".",
    *,
    manifest: WritableManifest | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    context_file: str | None = None,
    workspace: str | None = None,
    final_response: bool = False,
    output_sink: RunOutputSink | None = None,
    auto_approve_tools: bool = False,
    publish_profile_env: bool = True,
    load_dot_env: bool = False,
) -> RunResult:
    """Run an agent. Equivalent to ``abt run -s AGENT -p PROMPT``.

    *prompt* is resolved exactly like the CLI's (literal text or a ``prompts/`` name).
    Compiles the project (scoped to *agent*) when *manifest* is omitted.
    """
    result: RunResult = await _invoke_runner(
        "run",
        project_root,
        manifest=manifest,
        load_dot_env=load_dot_env,
        select=agent,
        prompt=prompt,
        target=target,
        profiles_dir=str(profiles_dir) if profiles_dir else None,
        profile=profile,
        context_file=context_file,
        workspace=workspace,
        final_response=final_response,
        output_sink=output_sink,
        auto_approve_tools=auto_approve_tools,
        publish_profile_env=publish_profile_env,
    )
    return result


async def create(
    project_root: str | Path,
    prompt: str,
    *,
    confirm: Callable[[str], bool] | None = None,
    auto_approve: bool = False,
    ask: Callable[[str], str] | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    max_attempts: int | None = None,
    timeout_seconds: float | None = None,
    publish_profile_env: bool = True,
    skip_dirs: frozenset[str] = frozenset(),
    allow_python: bool = False,
    load_dot_env: bool = False,
) -> ScaffoldResult:
    """Generate agent/workflow/source/exposure/test files from a prompt. Equivalent to ``abt create -p PROMPT``.

    Compiles the plan in a copy of the project before anything is written; a failed or
    declined run leaves the project untouched. Only adds files — a name collision always
    fails. Requires ``auto_approve=True`` or a *confirm* callback (``str -> bool``, given
    the full summary of the files that would be created) — there is no silent-apply default.
    *max_attempts* and *timeout_seconds* default to
    :data:`abt.commands.scaffold.DEFAULT_MAX_ATTEMPTS` / :data:`~abt.commands.scaffold.DEFAULT_TIMEOUT_SECONDS`
    (same as the CLI) when omitted. *skip_dirs* excludes resource kinds, e.g. ``{"tests"}``
    for ``--no-test``. *allow_python* permits ``*.py`` files, which run while the plan is
    validated — off by default; see ``abt create --allow-python``. If the prompt is too
    ambiguous, the model can ask one clarifying question instead of a plan; pass *ask*
    (``str -> str``) to answer it. A question never uses up an attempt. Without *ask*, the
    model is told to proceed on its best reasonable assumption instead.
    """
    from abt.commands.create import create_from_prompt
    from abt.commands.scaffold import DEFAULT_MAX_ATTEMPTS, DEFAULT_TIMEOUT_SECONDS

    if load_dot_env:
        _load_dot_env(project_root)
    return await create_from_prompt(
        project_root,
        prompt,
        confirm=confirm,
        auto_approve=auto_approve,
        ask=ask,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        max_attempts=max_attempts if max_attempts is not None else DEFAULT_MAX_ATTEMPTS,
        timeout_seconds=timeout_seconds if timeout_seconds is not None else DEFAULT_TIMEOUT_SECONDS,
        publish_profile_env=publish_profile_env,
        skip_dirs=skip_dirs,
        allow_python=allow_python,
    )


async def modify(
    project_root: str | Path,
    prompt: str,
    *,
    confirm: Callable[[str], bool] | None = None,
    auto_approve: bool = False,
    ask: Callable[[str], str] | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    max_attempts: int | None = None,
    timeout_seconds: float | None = None,
    publish_profile_env: bool = True,
    allow_python: bool = False,
    load_dot_env: bool = False,
) -> ScaffoldResult:
    """Change existing project files from a prompt. Equivalent to ``abt modify -p PROMPT``.

    Existing files change only through exact-text edits, and the plan is compiled in a copy of
        the project first, so a failed or declined run leaves the project untouched. Requires
        ``auto_approve=True`` or a *confirm* callback (``str -> bool``, given the full diff of the
        pending change) — there is no silent-apply default. *max_attempts* and *timeout_seconds* default to
        :data:`abt.commands.scaffold.DEFAULT_MAX_ATTEMPTS` / :data:`~abt.commands.scaffold.DEFAULT_TIMEOUT_SECONDS`
        (same as the CLI) when omitted. *allow_python* permits ``*.py`` files, which run while
        the plan is validated — off by default; see ``abt modify --allow-python``. If the
        prompt is too ambiguous, the model can ask one clarifying question instead of a plan;
        pass *ask* (``str -> str``) to answer it. A question never uses up an attempt. Without
        *ask*, the model is told to proceed on its best reasonable assumption instead.
    """
    from abt.commands.modify import modify_from_prompt
    from abt.commands.scaffold import DEFAULT_MAX_ATTEMPTS, DEFAULT_TIMEOUT_SECONDS

    if load_dot_env:
        _load_dot_env(project_root)
    return await modify_from_prompt(
        project_root,
        prompt,
        confirm=confirm,
        auto_approve=auto_approve,
        ask=ask,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        max_attempts=max_attempts if max_attempts is not None else DEFAULT_MAX_ATTEMPTS,
        timeout_seconds=timeout_seconds if timeout_seconds is not None else DEFAULT_TIMEOUT_SECONDS,
        publish_profile_env=publish_profile_env,
        allow_python=allow_python,
    )


async def dispatch(
    workflow: str,
    project_root: str | Path = ".",
    *,
    manifest: WritableManifest | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    skip_sources: bool = False,
    skip_exposures: bool = False,
    skip_transformers: bool = False,
    skip_retrievers: bool = False,
    mock_sources: dict[str, str] | None = None,
    prompt_override: str | None = None,
    workspace: str | None = None,
    final_response: bool = False,
    output_sink: RunOutputSink | None = None,
    checkpoint_backend: str | None = None,
    checkpoint_thread_id: str | None = None,
    checkpoint_ephemeral: bool = False,
    expose: str | None = None,
    vars: dict[str, Any] | None = None,
    bypass_approvals: str | None = None,
    approval_thread_id: str | None = None,
    show_llm_output: bool = False,
    publish_profile_env: bool = True,
    load_dot_env: bool = False,
) -> Any:
    """Dispatch a workflow. Equivalent to ``abt dispatch -s WORKFLOW``.

    Handles sources → agents → transformers → exposures including HITL approval loops.
    Compiles the project (scoped to *workflow*) when *manifest* is omitted.

    *vars* overrides individual template variables (mirrors ``--vars``); project
    ``vars.yaml`` and ``abt.yaml vars:`` are layered underneath exactly as for the CLI.

    *bypass_approvals* passes a pre-authorised token to skip HITL gates — required
    for unattended / CI runs.  *show_llm_output* defaults to ``False`` for
    programmatic use; set to ``True`` to stream LLM output to stdout. *expose*
    is an ad-hoc exposure route (``type:value``, same as CLI ``--expose``).
    *checkpoint_ephemeral* forces the in-process ``memory`` checkpoint backend
    for this call (same as CLI ``--ephemeral``).
    """
    return await _invoke_runner(
        "dispatch",
        project_root,
        manifest=manifest,
        load_dot_env=load_dot_env,
        select=workflow,
        prompt=prompt_override or "",
        target=target,
        profiles_dir=str(profiles_dir) if profiles_dir else None,
        profile=profile,
        skip_sources=skip_sources,
        skip_exposures=skip_exposures,
        skip_transformers=skip_transformers,
        skip_retrievers=skip_retrievers,
        mock_sources=mock_sources,
        workspace=workspace,
        final_response=final_response,
        output_sink=output_sink,
        checkpoint_backend=checkpoint_backend,
        checkpoint_thread_id=checkpoint_thread_id,
        checkpoint_ephemeral=checkpoint_ephemeral,
        expose_raw=expose,
        vars=vars,
        bypass_approvals=bypass_approvals,
        approval_thread_id=approval_thread_id,
        show_llm_output=show_llm_output,
        publish_profile_env=publish_profile_env,
    )


async def test(
    project_root: str | Path = ".",
    *,
    manifest: WritableManifest | None = None,
    agents: list[str] | None = None,
    test_name: str | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    workspace: str | None = None,
    fail_fast: bool = False,
    publish_profile_env: bool = True,
    load_dot_env: bool = False,
) -> list[TestCaseResult]:
    """Run LLM-judge test suites. Equivalent to ``abt test``.

    Compiles the project first when *manifest* is omitted.
    """
    from abt.commands.test import test_project

    if load_dot_env:
        _load_dot_env(project_root)
    manifest = _ensure_manifest(manifest, project_root, target, profiles_dir, profile)

    return await test_project(
        project_root,
        manifest=manifest,
        agent_names=agents,
        test_name=test_name,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        workspace=workspace,
        fail_fast=fail_fast,
        publish_profile_env=publish_profile_env,
    )


async def discover(
    query: str,
    project_root: str | Path = ".",
    *,
    manifest: WritableManifest | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    top_k: int = 5,
    load_dot_env: bool = False,
) -> list[DiscoverMatch]:
    """Rank agents and workflows against a natural-language query. Equivalent to ``abt discover QUERY``.

    Compiles the project first when *manifest* is omitted.
    """
    from abt.commands.discover import discover_unified

    if load_dot_env:
        _load_dot_env(project_root)
    manifest = _ensure_manifest(manifest, project_root, target, profiles_dir, profile)
    return await discover_unified(query, manifest, top_k=top_k)


async def route(
    query: str,
    project_root: str | Path = ".",
    *,
    manifest: WritableManifest | None = None,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    load_dot_env: bool = False,
) -> RoutingDecision:
    """Pick the best-matching agent for a query. Backs ``abt run --auto``.

    Compiles the project first when *manifest* is omitted. Raises ``ValueError`` if routing fails.
    """
    from abt.commands.routing import route_query

    if load_dot_env:
        _load_dot_env(project_root)
    manifest = _ensure_manifest(manifest, project_root, target, profiles_dir, profile)
    return await route_query(query, manifest)


__all__ = ["compile", "create", "discover", "dispatch", "route", "run", "test"]
