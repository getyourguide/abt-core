"""Implementation of :class:`abt.AgentBuildTool`.

Kept out of :mod:`abt.__init__` so importing :mod:`abt.cli` (or any public
re-export via PEP 562 ``__getattr__``) does NOT drag in the runtime stack
(``langchain_core``, ``langgraph``, ``deepagents``). Touch this module only
through :class:`abt.AgentBuildTool`.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from abt.artifacts import WritableManifest
from abt.core.orchestrator import RunResult, run_agent
from abt.log import get_logger
from abt.mcps.registry import MCPRegistry, configure_mcp_sources
from abt.profiles.models import ProfileTarget
from abt.project import ProjectContext
from abt.runtime import (
    AgentConfig,
    ProjectRuntime,
    aget_config,
    project_runtime_var,
    reload_registry_from_manifest,
)
from abt.runtime.agent_build.agent_config import _replace_budget_middleware, _to_pos_int
from abt.runtime_context import activate_project

logger = get_logger(__name__)


__all__ = ["AgentBuildTool"]


class AgentBuildTool:
    """Project-scoped facade that wires runtime discovery paths.

    Requires a compiled ``WritableManifest`` -- use
    :func:`abt.artifacts.compile_manifest` to produce one.
    """

    def __init__(
        self,
        project_root: str | Path = ".",
        *,
        manifest: WritableManifest,
        config_overrides: dict | None = None,
        target: str | None = None,
        profiles_dir: str | Path | None = None,
        profile: dict[str, Any] | ProfileTarget | None = None,
        publish_profile_env: bool = True,
    ):
        from abt.artifacts.compile_workflow.required_scope import safe_required_scope_from_manifest

        # Scope ``credentials:``/``env:`` to what *manifest*'s compiled agents need — an unrelated
        # agent's unset secret must not block this run (same scoping as bootstrap).
        scope = safe_required_scope_from_manifest(manifest, Path(project_root).absolute())
        activate_project(
            project_root,
            profiles_dir=profiles_dir,
            target=target,
            publish_profile_env=publish_profile_env,
            profile=profile,
            project_config=manifest.project_config,
            required_namespaces=scope.credential_namespaces,
            required_env_vars=scope.env_var_names,
        )
        # ``.absolute()`` (not ``.resolve()``): *project_root* may be a git-sync-managed symlink
        # that gets rotated/pruned mid-dispatch. ``activate_project`` above already
        # published ``ABT_PROJECT_ROOT`` as a logical path; resolving it again here would build
        # ``self.context`` (and everything ``apply_env()`` publishes) on the physical worktree,
        # silently undoing that and pinning every downstream path for the run's lifetime.
        root = Path(project_root).absolute()
        self.context = ProjectContext.from_root(root, overrides=config_overrides)
        self.context.apply_env()
        self._runtime = ProjectRuntime(mcp_registry=MCPRegistry())
        self._runtime.mcp_registry.clear_cache()
        self.context.validate_mcps_path()
        configure_mcp_sources(
            self.context.mcps_dir,
            clear_existing=True,
            registry=self._runtime.mcp_registry,
            project_root=self.context.project_root,
        )
        reload_registry_from_manifest(manifest, project_root=root, runtime=self._runtime)

    async def get_config(
        self,
        name: str,
        *,
        run_results_dir: Path | None = None,
    ) -> AgentConfig:
        prev = project_runtime_var.get()
        if prev is not self._runtime:
            token = project_runtime_var.set(self._runtime)
            try:
                return await aget_config(
                    name,
                    run_results_dir=run_results_dir or self.context.run_results_dir,
                )
            finally:
                project_runtime_var.reset(token)
        return await aget_config(
            name,
            run_results_dir=run_results_dir or self.context.run_results_dir,
        )

    async def run_by_name(self, name: str, prompt: str, **kwargs) -> RunResult:
        opts = dict(kwargs)
        run_results_dir = opts.pop("run_results_dir", None) or self.context.run_results_dir
        cli_mmc = opts.pop("max_model_calls", None)
        cli_mtt = opts.pop("max_total_tokens", None)
        run_model_id = opts.pop("model_id", None)
        run_temperature = opts.pop("temperature", None)
        skip_handlers = bool(opts.pop("skip_handlers", False))
        confirmation_gate = opts.pop("confirmation_gate", None)
        checkpoint_spec = opts.pop("checkpoint_spec", None)
        source_thread_keys = opts.pop("source_thread_keys", None)
        run_id = opts.pop("run_id", None)
        token = project_runtime_var.set(self._runtime)
        try:
            config = await self.get_config(name, run_results_dir=run_results_dir)
            repl: dict = {}
            if cli_mmc is not None or cli_mtt is not None:
                repl["middleware_declarations"] = _replace_budget_middleware(
                    list(config.middleware_declarations), _to_pos_int(cli_mmc), _to_pos_int(cli_mtt)
                )
            if run_model_id is not None:
                mid = str(run_model_id).strip()
                if mid:
                    repl["model_id"] = mid
            if run_temperature is not None:
                try:
                    temp_val = float(run_temperature)
                    merged_kw = dict(config.model_kwargs)
                    merged_kw["temperature"] = temp_val
                    repl["model_kwargs"] = merged_kw
                except (TypeError, ValueError):
                    logger.warning("Invalid temperature override %r ignored", run_temperature)
            if repl:
                config = replace(config, **repl)
            return await run_agent(
                config,
                prompt,
                run_results_dir=run_results_dir,
                thread_context=opts.get("thread_context"),
                output_sink=opts.get("output_sink"),
                deadline_check=opts.get("deadline_check"),
                thread_id=opts.get("thread_id"),
                stream_processor=opts.get("stream_processor"),
                skip_handlers=skip_handlers,
                confirmation_gate=confirmation_gate,
                checkpoint_spec=checkpoint_spec,
                source_thread_keys=source_thread_keys,
                run_id=run_id,
                images=opts.get("images"),
            )
        finally:
            project_runtime_var.reset(token)
