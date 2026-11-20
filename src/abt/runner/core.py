"""Python SDK :class:`AbtRunner` (dbt-style programmatic CLI)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar

from abt.artifacts import WritableManifest
from abt.commands.compile import compile_project
from abt.commands.doctor import doctor_project
from abt.commands.list import list_project
from abt.commands.run import run_project_invocation
from abt.commands.test import test_project
from abt.infra.env import load_dot_env as _load_dot_env
from abt.infra.stateless_run import export_run_artifacts, stateless_invocation
from abt.log import get_logger
from abt.packages.install import install_declared_packages
from abt.profiles.models import ProfileTarget
from abt.runner._dry_run_plan import run_plan, test_plan
from abt.runner.cli_args import (
    RunnerCommand,
    RunnerInvokeOptions,
    parse_runner_cli_args,
)
from abt.runner.option_spec import validate_profile_arg
from abt.runner.preparation import (
    _sync_prepare_dispatch,
    _sync_prepare_run,
    _sync_prepare_test,
)

logger = get_logger(__name__)

_FILE_LOG_COMMANDS = frozenset({"run", "dispatch", "compile", "test"})


def _runner_uses_embedded_logging(*, configure_logging: bool) -> bool:
    """True when logging belongs to the host: the caller opted out (``configure_logging=False``,
    the SDK) or the host app already configured the root logger."""
    return not configure_logging or bool(logging.getLogger().handlers)


def _runner_debug(opts: RunnerInvokeOptions) -> bool:
    from abt.commands.flags import cli_overrides_from_runner_opts, effective_debug

    return effective_debug(
        None,
        project_root=opts.project_root,
        command=opts.command,
        cli=cli_overrides_from_runner_opts(opts),
    )


@contextmanager
def _runner_file_log_capture(
    opts: RunnerInvokeOptions,
    *,
    exec_workspace: str | None = None,
    debug: bool,
    configure_logging: bool,
):
    """Capture logs under the effective workspace (stateless scratch dir when applicable)."""
    from abt.infra.cli_logging import (
        cli_file_log_capture,
        host_configured_root_logging,
        join_file_capture,
        resolve_workspace_base,
    )

    if opts.stateless and exec_workspace:
        base = Path(exec_workspace).resolve()
    else:
        base = resolve_workspace_base(opts.project_root, opts.workspace)
    with join_file_capture(base) as joined:
        if joined:
            # A service (``abt watch``) or an overlapping run already owns ``abt.log``: opening it again
            # (``mode="w"``) would truncate it and interleave the two handlers' writes at independent offsets.
            yield base
    if joined:
        return
    # Deliberately not ``_runner_uses_embedded_logging``: that guard also decides whether the console is
    # (re)configured and must treat abt's own CLI handler as "already set up"; here only a handler abt did
    # not install confines the capture to the ``abt`` logger, so project loggers still reach abt.log.
    with cli_file_log_capture(
        base,
        abt_logger_only=not configure_logging or host_configured_root_logging(),
        debug=debug,
    ):
        yield base


@contextmanager
def _agent_own_turn_scope(prep: Any, opts: RunnerInvokeOptions):
    """Bind the agent-grain input-side resolver for ``abt run``.

    ``abt dispatch`` binds its own copy in ``abt.commands.dispatch_run.workflow_phase`` (it
    already has a resolved profile at bind time); here the project profile isn't activated
    yet — only once the selected agent's own ``AgentBuildTool`` runs — so
    ``build_agent_own_turn_resolver`` is told ``profile=None`` and resolves it lazily, per
    lookup, once a dependency actually needs its own turn composed.
    """
    from abt.commands.dispatch_run.compose_phase import build_agent_own_turn_resolver
    from abt.context import VarCallable
    from abt.contracts.sinks import current_agent_own_turn

    resolver = build_agent_own_turn_resolver(
        manifest=prep.runtime_manifest,
        var_callable=VarCallable(dict(prep.merged_template_vars)),
        profile=None,
        project_root=prep.root,
        providers_dir=prep.providers_dir,
        dry_run=opts.dry_run,
        skip_retrievers=opts.skip_retrievers,
    )
    token = current_agent_own_turn.set(resolver)
    try:
        yield
    finally:
        current_agent_own_turn.reset(token)


def _export_runner_artifacts(
    opts: RunnerInvokeOptions,
    *,
    run_results_dir: Path,
    run_id: str | None = None,
) -> None:
    if opts.stateless and opts.artifact_dir:
        export_run_artifacts(
            run_results_dir=run_results_dir,
            artifact_dir=Path(opts.artifact_dir),
            run_id=run_id,
        )


@dataclass
class AbtRunnerResult:
    """Outcome of :meth:`AbtRunner.invoke` / :meth:`AbtRunner.ainvoke` (dbt-style)."""

    success: bool
    result: Any = None
    exception: BaseException | None = None
    #: Populated on ``--dry-run``: the typed :class:`~abt.commands.dry_run.DryRunPlan`
    #: behind the ``result`` dict, so callers (the CLI) can render it.
    plan: Any = None


class _RunnerCommandDispatcher:
    """Maps each CLI command to the corresponding :class:`AbtRunner` coroutine handler."""

    _METHOD_BY_CMD: ClassVar[dict[RunnerCommand, str]] = {
        "compile": "_cmd_compile",
        "list": "_cmd_list",
        "run": "_cmd_run",
        "test": "_cmd_test",
        "doctor": "_cmd_doctor",
        "dispatch": "_cmd_dispatch",
        "deps": "_cmd_deps",
    }

    @classmethod
    async def adispatch(cls, runner: AbtRunner, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        meth = cls._METHOD_BY_CMD[opts.command]
        return await getattr(runner, meth)(opts)


class AbtRunner:
    """Invoke abt commands from Python (similar to dbt's :class:`dbtRunner`).

    The runner avoids writing profile ``env:`` entries to :data:`os.environ` during bootstrap
    and for direct ``compile`` / ``list`` invocations (see ``publish_profile_env`` on
    :func:`~abt.profiles.load_profile`). Use :func:`~abt.runtime_context.get_profile` for
    credentials. The interactive ``abt`` CLI still publishes profile env by default.
    """

    def __init__(
        self,
        *,
        project_root: str | Path = ".",
        manifest: WritableManifest | None = None,
        callbacks: list[Callable[[str, Any], None]] | None = None,
        target: str | None = None,
        profiles_dir: str | Path | None = None,
        profile: dict[str, Any] | ProfileTarget | None = None,
        vars: dict[str, object] | None = None,
        load_dot_env: bool = False,
        configure_logging: bool = True,
    ) -> None:
        """*configure_logging* ``False`` leaves the root logger alone even when the host has no
        handlers (abt still captures its own ``abt`` logger to ``<workspace>/logs/abt.log``) —
        what an embedding application wants; the default matches the CLI."""
        validate_profile_arg(profile, label="AbtRunner keyword 'profile'")
        if load_dot_env:
            _load_dot_env(project_root)
        self._project_root = str(project_root)
        self._manifest: WritableManifest | None = manifest
        self._callbacks = list(callbacks or [])
        self._default_target = target
        self._default_profiles_dir = str(profiles_dir) if profiles_dir else None
        self._default_profile = profile
        self._default_vars = dict(vars) if vars else None
        self._configure_logging = configure_logging

    def _emit(self, phase: str, data: Any = None) -> None:
        for cb in self._callbacks:
            try:
                cb(phase, data)
            except Exception:
                logger.exception("AbtRunner callback failed for phase %s", phase)

    def _apply_defaults(self, opts: RunnerInvokeOptions) -> None:
        if opts.target is None:
            opts.target = self._default_target
        if opts.profiles_dir is None:
            opts.profiles_dir = self._default_profiles_dir
        if opts.profile is None:
            opts.profile = self._default_profile
        if self._default_vars:
            merged = dict(self._default_vars)
            if opts.cli_vars:
                merged.update(opts.cli_vars)
            opts.cli_vars = merged

    def invoke(self, args: list[str], **kwargs: Any) -> AbtRunnerResult:
        """Synchronous invocation (uses :func:`asyncio.run` internally)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.ainvoke(args, **kwargs))
        raise RuntimeError(
            "AbtRunner.invoke() cannot be used inside a running event loop; use await ainvoke() instead."
        )

    async def ainvoke(self, args: list[str], **kwargs: Any) -> AbtRunnerResult:
        try:
            opts = parse_runner_cli_args(
                args,
                kwargs,
                default_project_root=self._project_root,
            )
        except (ValueError, TypeError) as exc:
            return AbtRunnerResult(success=False, result=None, exception=exc)

        self._apply_defaults(opts)

        from abt.commands.flags import (
            apply_invocation_flags_to_runner_opts,
            cli_overrides_from_runner_opts,
            invocation_flags_scope,
        )
        from abt.contracts.flags import get_invocation_flags
        from abt.contracts.tools import isolated_run_scope
        from abt.infra.cli_logging import configure_cli_logging
        from abt.infra.run_identity import bind_invocation_id_scope, format_run_id, run_id_context_scope
        from abt.runtime.agent_build.background_subagent_middleware import drain_live_tasks

        # Bound for the whole invocation (not just `adispatch` below) so that
        # `drain_live_tasks` in `finally` can still scope to it — draining a
        # different, concurrently-running invocation's background tasks out
        # from under it would make that invocation report them `lost`.
        #
        # `_cmd_run`/`_cmd_dispatch` rebind `run_id_context_scope` to a
        # per-agent run id for artifact/log naming, so `drain_live_tasks`
        # scopes off `bind_invocation_id_scope` instead, which stays bound to
        # `invocation_run_id` for the whole call below.
        invocation_run_id = format_run_id(kind="invoke", subject=opts.command or "run")
        # The isolated-tool environments span the invocation, so background subagents drained below still have theirs.
        with run_id_context_scope(invocation_run_id), bind_invocation_id_scope(invocation_run_id), isolated_run_scope():
            try:
                with invocation_flags_scope(
                    project_root=opts.project_root,
                    command=opts.command,
                    cli=cli_overrides_from_runner_opts(opts),
                ):
                    inv_flags = get_invocation_flags()
                    if inv_flags is not None:
                        apply_invocation_flags_to_runner_opts(opts, inv_flags)
                    if opts.command in _FILE_LOG_COMMANDS and not opts.dry_run:
                        if not _runner_uses_embedded_logging(configure_logging=self._configure_logging):
                            configure_cli_logging(
                                debug=_runner_debug(opts),
                                final_response=opts.final_response,
                            )
                    return await _RunnerCommandDispatcher.adispatch(self, opts)
            except Exception as exc:
                logger.exception("AbtRunner command failed")
                return AbtRunnerResult(success=False, result=None, exception=exc)
            finally:
                # A background subagent runs independently of the parent's outcome —
                # `asyncio.run()` cancels any task still pending in this loop at
                # shutdown, so it must be drained here regardless of success/failure.
                await drain_live_tasks(run_id=invocation_run_id)

    async def _cmd_compile(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        root = opts.project_root
        self._emit("before:compile", None)
        try:
            if self._manifest is not None and not opts.select:
                m = self._manifest
            else:
                with stateless_invocation(
                    project_root=opts.project_root,
                    workspace=opts.workspace,
                    stateless=opts.stateless,
                ) as exec_ws:
                    with _runner_file_log_capture(
                        opts,
                        exec_workspace=exec_ws,
                        debug=_runner_debug(opts),
                        configure_logging=self._configure_logging,
                    ):
                        m = await asyncio.to_thread(
                            compile_project,
                            root,
                            target=opts.target,
                            profiles_dir=opts.profiles_dir,
                            profile=opts.profile,
                            cli_vars=opts.cli_vars,
                            compile_selector=opts.select,
                            write_manifest_file=not opts.no_manifest,
                            no_manifest=opts.no_manifest,
                            lazy=opts.lazy,
                            publish_profile_env=opts.publish_profile_env,
                            stateless=opts.stateless,
                            workspace=exec_ws if opts.stateless else opts.workspace,
                        )
                if not opts.select:
                    self._manifest = m
        except Exception as exc:
            self._emit("after:compile", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)
        self._emit("after:compile", m)
        return AbtRunnerResult(success=True, result=m, exception=None)

    async def _cmd_list(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        root = opts.project_root
        self._emit("before:list", None)
        try:
            out = await asyncio.to_thread(
                list_project,
                root,
                target=opts.target,
                profiles_dir=opts.profiles_dir,
                profile=opts.profile,
                cli_vars=opts.cli_vars,
                by_tags=opts.by_tags,
                publish_profile_env=False,
                list_selector=opts.select,
                filter_agent=opts.filter_agent,
            )
        except Exception as exc:
            self._emit("after:list", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)
        self._emit("after:list", out)
        return AbtRunnerResult(success=True, result=out, exception=None)

    async def _cmd_run(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:

        from abt.artifacts.run_config import resolve_checkpoint_spec
        from abt.infra.run_identity import format_run_id

        self._emit("before:run", None)
        try:
            from abt.core.handlers.runtime import handler_fail_fast_scope

            with (
                handler_fail_fast_scope(opts.fail_on_handler_error),
                stateless_invocation(
                    project_root=opts.project_root,
                    workspace=opts.workspace,
                    stateless=opts.stateless,
                ) as exec_ws,
            ):
                with _runner_file_log_capture(
                    opts,
                    exec_workspace=exec_ws,
                    debug=_runner_debug(opts),
                    configure_logging=self._configure_logging,
                ):
                    prep_opts = replace(opts, workspace=exec_ws) if opts.stateless else opts
                    prep = await asyncio.to_thread(_sync_prepare_run, prep_opts, self._manifest)
                    if not opts.select:
                        self._manifest = prep.manifest
                    if opts.dry_run:
                        plan, plan_dict = run_plan(prep, opts)
                        self._emit("after:run", plan)
                        return AbtRunnerResult(success=True, result=plan_dict, exception=None, plan=plan)
                    assert prep.selected is not None
                    assert prep.runtime_manifest is not None
                    assert prep.resolved_prompt is not None
                    checkpoint_spec = resolve_checkpoint_spec(
                        prep.runtime_manifest,
                        prep.selected.name,
                        kind="agent",
                        cli_backend=opts.checkpoint_backend,
                        cli_thread_id=opts.checkpoint_thread_id,
                        ephemeral=opts.checkpoint_ephemeral,
                    )
                    agent_name = prep.selected.name
                    invocation_run_id = format_run_id(kind="run", subject=agent_name)
                    # ``run_project_invocation`` binds the run-id scope and fires
                    # ``run_lifecycle.on_start`` / ``on_end`` — same choke point
                    # as ``abt run`` so programmatic runs get identical auditing.
                    with _agent_own_turn_scope(prep, opts):
                        rr = await run_project_invocation(
                            prep.selected,
                            prep.resolved_prompt,
                            opts.context_file,
                            str(prep.root),
                            manifest=prep.runtime_manifest,
                            target=opts.target,
                            fail_on_handler_error=opts.fail_on_handler_error,
                            run_id=invocation_run_id,
                            profiles_dir=opts.profiles_dir,
                            profile=opts.profile,
                            workspace=prep.exec_workspace or exec_ws or opts.workspace,
                            final_response=opts.final_response,
                            show_llm_output=opts.show_llm_output,
                            output_sink=opts.output_sink,
                            auto_approve_tools=opts.auto_approve_tools,
                            checkpoint_spec=checkpoint_spec,
                            publish_profile_env=opts.publish_profile_env,
                            images=opts.images,
                        )
                    _export_runner_artifacts(
                        opts,
                        run_results_dir=prep.run_results_dir,
                        # getattr: duck-typed results (test fakes) may omit the
                        # field — tolerated when absent.
                        run_id=getattr(rr, "workspace_run_id", None) or None,
                    )
        except Exception as exc:
            self._emit("after:run", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)

        ok = bool(rr.ok) and not bool(rr.error)
        self._emit("after:run", rr)
        return AbtRunnerResult(success=ok, result=rr, exception=None)

    async def _cmd_test(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        from abt.commands.flags import effective_fail_fast

        self._emit("before:test", None)
        try:
            with _runner_file_log_capture(opts, debug=_runner_debug(opts), configure_logging=self._configure_logging):
                prep = await asyncio.to_thread(_sync_prepare_test, opts, self._manifest)
                if not opts.select:
                    self._manifest = prep.manifest
                if opts.dry_run:
                    plan, plan_dict = test_plan(prep)
                    self._emit("after:test", plan)
                    return AbtRunnerResult(success=True, result=plan_dict, exception=None, plan=plan)
                results = await test_project(
                    prep.project_root,
                    manifest=prep.runtime_manifest,
                    agent_names=prep.agent_names,
                    test_name=prep.test_name,
                    target=opts.target,
                    profiles_dir=opts.profiles_dir,
                    profile=opts.profile,
                    workspace=opts.workspace,
                    fail_fast=effective_fail_fast(opts.fail_fast),
                    quiet=opts.quiet,
                    no_progress=opts.no_progress,
                    debug=_runner_debug(opts),
                    final_response=opts.final_response,
                    publish_profile_env=opts.publish_profile_env,
                )
        except Exception as exc:
            self._emit("after:test", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)

        success = all(r.passed for r in results) if results else True
        self._emit("after:test", results)
        return AbtRunnerResult(success=success, result=results, exception=None)

    async def _cmd_doctor(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        self._emit("before:doctor", None)
        try:
            prep = await asyncio.to_thread(_sync_prepare_test, opts, self._manifest)
            if not opts.select:
                self._manifest = prep.manifest
            report = await doctor_project(
                prep.project_root,
                prep.runtime_manifest,
                deep=opts.deep,
                filter_tag=opts.filter_tag,
            )
        except Exception as exc:
            self._emit("after:doctor", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)

        self._emit("after:doctor", report)
        return AbtRunnerResult(success=True, result=report, exception=None)

    async def _cmd_dispatch(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        from abt.infra.run_identity import format_run_id, get_run_id, run_id_context_scope

        self._emit("before:dispatch", None)
        # Bind the run id around the *entire* dispatch (prepare + agent build + run),
        # not just run_manifest_workflow — otherwise the noisy setup lines (agent
        # factory, llm_providers, mcp loaders) stay unattributed. asyncio.to_thread
        # copies contextvars, so the prepare worker thread inherits the binding too.
        # Reuse an id already bound by the caller (e.g. the watch dispatcher) so the
        # watch layer and run layer share one correlation id; otherwise generate one.
        invocation_run_id = get_run_id() or format_run_id(kind="dispatch", subject=(opts.select or "").strip())
        try:
            with run_id_context_scope(invocation_run_id):
                with stateless_invocation(
                    project_root=opts.project_root,
                    workspace=opts.workspace,
                    stateless=opts.stateless,
                ) as exec_ws:
                    with _runner_file_log_capture(
                        opts,
                        exec_workspace=exec_ws,
                        debug=_runner_debug(opts),
                        configure_logging=self._configure_logging,
                    ):
                        prep_opts = replace(opts, workspace=exec_ws) if opts.stateless else opts
                        prep = await asyncio.to_thread(_sync_prepare_dispatch, prep_opts, self._manifest)
                        self._manifest = prep.manifest
                        # Bootstrap ran in a worker thread; ``ContextVar`` profile must exist on this loop thread.
                        from abt.exceptions import ProfileError
                        from abt.runtime_context import activate_project, get_profile

                        akw = {
                            "profiles_dir": Path(opts.profiles_dir).resolve() if opts.profiles_dir else None,
                            "target": opts.target,
                            "publish_profile_env": opts.publish_profile_env,
                            "project_config": prep.manifest.project_config,
                        }
                        if opts.profile is not None:
                            activate_project(prep.root, profile=opts.profile, **akw)
                        else:
                            # Programmatic callers (e.g. abt watch) may have a profile active on
                            # this loop thread already; reuse it rather than re-loading from disk
                            # (which crashes for inline profiles with no profiles.yaml).
                            try:
                                get_profile()
                            except ProfileError:
                                from abt.artifacts.compile_workflow.required_scope import (
                                    safe_required_scope_from_manifest,
                                )

                                scope = safe_required_scope_from_manifest(prep.manifest, prep.root)
                                activate_project(
                                    prep.root,
                                    required_namespaces=scope.credential_namespaces,
                                    required_env_vars=scope.env_var_names,
                                    **akw,
                                )

                        from abt.commands.dispatch_run import run_manifest_workflow

                        result = await run_manifest_workflow(
                            prep.workflow_name,
                            manifest=prep.manifest,
                            project_root=str(prep.root),
                            merged_template_vars=prep.merged_template_vars,
                            providers_dir=prep.providers_dir,
                            skip_sources=opts.skip_sources,
                            context_file=opts.context_file,
                            target=opts.target,
                            profiles_dir=opts.profiles_dir,
                            workspace=prep.exec_workspace or exec_ws or opts.workspace,
                            final_response=opts.final_response,
                            show_llm_output=opts.show_llm_output,
                            output_sink=opts.output_sink,
                            no_progress=opts.quiet or opts.no_progress,
                            skip_exposures=opts.skip_exposures,
                            skip_transformers=opts.skip_transformers,
                            skip_retrievers=opts.skip_retrievers,
                            exposure_plan=opts.exposure_plan,
                            mock_sources=opts.mock_sources,
                            expose_raw=opts.expose_raw,
                            prompt_override=prep.prompt_override,
                            profile=opts.profile,
                            publish_profile_env=opts.publish_profile_env,
                            checkpoint_backend=opts.checkpoint_backend,
                            checkpoint_thread_id=opts.checkpoint_thread_id,
                            checkpoint_ephemeral=opts.checkpoint_ephemeral,
                            bypass_approvals=opts.bypass_approvals,
                            approval_thread_id=opts.approval_thread_id,
                            run_id=invocation_run_id,
                            images=opts.images,
                        )
                        _export_runner_artifacts(
                            opts,
                            run_results_dir=prep.run_results_dir,
                            run_id=getattr(result, "workspace_run_id", None) or None,
                        )
        except Exception as exc:
            self._emit("after:dispatch", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)

        ok = bool(result.ok) and not bool(result.error)
        self._emit("after:dispatch", result)
        return AbtRunnerResult(success=ok, result=result, exception=None)

    async def _cmd_deps(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
        self._emit("before:deps", None)
        root = Path(opts.project_root).absolute()
        try:
            paths = await asyncio.to_thread(install_declared_packages, root, clean=opts.clean, upgrade=opts.upgrade)
        except Exception as exc:
            self._emit("after:deps", exc)
            return AbtRunnerResult(success=False, result=None, exception=exc)
        self._emit("after:deps", paths)
        return AbtRunnerResult(success=True, result=paths, exception=None)


__all__ = ["AbtRunner", "AbtRunnerResult"]
