"""Top-level coordinator: build :class:`~abt.runtime.AgentConfig` from agent nodes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deepagents.middleware.subagents import CompiledSubAgent

from abt.contracts.tools import ToolImportFailure, ToolResource
from abt.log import get_logger
from abt.packages.discovery import packages_base_dir
from abt.project import ProjectConfig
from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations, few_shot_kw, resolve_agent_config
from abt.runtime.agent_build.budget_resolver import resolve_agent_budgets
from abt.runtime.agent_build.delegation_graph import build_delegation_entry
from abt.runtime.agent_build.feature_settings import select_system_prompt, supervisor_has_file_tools
from abt.runtime.agent_build.timeout_resolver import resolve_agent_timeouts
from abt.runtime.agent_node import AgentNode
from abt.runtime.effective_config import (
    get_guardrail_context,
    guardrail_context_scope,
    resolve_top_level_agent_recursion_limit,
)
from abt.runtime.tool_registry import ManifestToolRegistry
from abt.runtime.tooling_resolver import ToolingResolver

if TYPE_CHECKING:
    from abt.runtime import AgentConfig

logger = get_logger(__name__)


def _is_loom_dep(node: AgentNode) -> bool:
    """True if *node* is a loom dependency (imported or remote) rather than a local agent."""
    from abt.loom.resolver import is_loom_origin

    if getattr(node, "loom_remote", None) is not None:
        return True
    return is_loom_origin(getattr(node, "_loom_origin", "local"))


async def build_agent_config_from_node(
    name: str,
    node: AgentNode,
    nodes: dict[str, AgentNode],
    *,
    tools_registry: dict[str, object],
    run_results_dir: Path,
    few_shots_dir: Path,
    pre_loaded_few_shots_by_name: dict[str, list[str]] | None,
    package_root: Path,
    abt_project_root: Path,
    default_run_results_dir: Path,
    runtime_no_file_tools_prompt_by_name: dict[str, str] | None = None,
    nesting_level: int = 0,
    project_confirmation: dict[str, Any] | None = None,
    project_tools: dict[str, Any] | None = None,
    project_general_purpose: bool | None = None,
    _project_cfg: ProjectConfig | None = None,
) -> AgentConfig:
    """Build a full :class:`~abt.runtime.AgentConfig` for *node*.

    ``abt_project_root`` is the workspace directory that contains ``abt.yaml`` (same root passed to
    :func:`~abt.runtime.config_scanner.scan_agent_configs_from_manifest`). It is used for recursion-limit
    resolution; ``package_root`` may differ when the package layout is overridden.

    ``_project_cfg`` is an already-loaded :class:`~abt.project.ProjectConfig` scoped for *name*.
    Omit on the outermost call — each agent frame resolves its own scoped config (workflow scope
    from :class:`~abt.runtime.effective_config.GuardrailContext`, agent scope from *name*).
    """
    if _project_cfg is None:
        from abt.runtime.effective_config import resolve_project_config_for_agent

        _project_cfg = resolve_project_config_for_agent(abt_project_root, name)
    resolved_project_confirmation = (
        project_confirmation if project_confirmation is not None else _project_cfg.confirmation
    )
    resolved_project_tools = project_tools if project_tools is not None else _project_cfg.tools
    resolved_project_gp = (
        project_general_purpose if project_general_purpose is not None else _project_cfg.general_purpose_subagent
    )
    resolved_project_tool_result_cache = _project_cfg.tool_result_cache

    _head_mw = _resolve_middleware_declarations(node, _project_cfg)
    _, head_hard = resolve_agent_timeouts(middleware_declarations=_head_mw)
    _, head_max_total_tokens = resolve_agent_budgets(
        role="supervisor",
        middleware_declarations=_head_mw,
    )
    logger.info("Building agent %r", name)

    resolver = ToolingResolver(
        tools_registry=tools_registry,
        package_root=package_root,
        few_shots_dir=few_shots_dir,
        project_root=abt_project_root,
    )
    few_fb = few_shot_kw(pre_loaded_few_shots_by_name, name)
    head_t = await resolver.resolve(
        node,
        agent_label=name,
        skill_run_results_dir=default_run_results_dir,
        run_results_dir=run_results_dir,
        few_shot_bodies=few_fb,
    )
    skills, skill_allowlist = head_t.skills, head_t.skill_allowlist
    few_shots_msgs = head_t.few_shots
    tools = head_t.tools

    subagents: list[CompiledSubAgent] = []

    # Delegates follow the stage of the agent that delegates to them: one that opted back into ``steering``
    # in a later workflow stage hands that on, so its subagents are not built under the stage-off layer.
    ambient = get_guardrail_context()
    delegate_ctx = ambient
    if ambient is not None and ambient.downstream_stage and any("steering" in e for e in _head_mw):
        delegate_ctx = replace(ambient, downstream_stage=False)

    for dep_name, dep_overrides in node.iter_activates_items():
        dep_node = nodes.get(dep_name)
        if dep_node is None:
            logger.warning(
                "Unknown subagents key '%s' for agent '%s' — skipping",
                dep_name,
                name,
            )
            continue
        # Loom deps are capability edges (a contract with another team) that set their OWN subtree
        # depth per-reference (`depth: N`); unset = unbounded so the upstream agent works out of the
        # box. Local deps always wire their full closure.
        dep_budget = dep_overrides.get("depth", None) if _is_loom_dep(dep_node) else None
        with guardrail_context_scope(delegate_ctx):
            ent = await build_delegation_entry(
                dep_name,
                dep_node,
                dep_overrides,
                dep_budget,
                nodes=nodes,
                nesting_level=nesting_level + 1,
                resolver=resolver,
                run_results_dir=run_results_dir,
                pre_loaded_few_shots_by_name=pre_loaded_few_shots_by_name,
                package_root=package_root,
                abt_project_root=abt_project_root,
                default_run_results_dir=default_run_results_dir,
                runtime_no_file_tools_prompt_by_name=runtime_no_file_tools_prompt_by_name,
                parent_agent_name=name,
                parent_hard_timeout_seconds=head_hard,
                parent_max_total_tokens=head_max_total_tokens,
            )
        subagents.append(ent)

    # Leaf supervisors use inline context. Delegating supervisors only embed
    # ``/workspace/context/...`` paths when ``expose_fs_tools`` is enabled.
    supervisor_prompt = select_system_prompt(
        node,
        has_file_tools=supervisor_has_file_tools(node, has_subagents=bool(subagents)),
        runtime_no_file_tools_prompt=(
            runtime_no_file_tools_prompt_by_name.get(node.name) if runtime_no_file_tools_prompt_by_name else None
        ),
    )

    top_rl = resolve_top_level_agent_recursion_limit(
        node=node,
        project_root=abt_project_root,
        project_config=_project_cfg,
    )
    return resolve_agent_config(
        node,
        role="supervisor",
        name=name,
        system_prompt=supervisor_prompt,
        tools=tools,
        few_shots=few_shots_msgs,
        skills=skills,
        skill_allowlist=skill_allowlist,
        subagents=subagents,
        recursion_limit=top_rl,
        project_root=abt_project_root,
        project_config=_project_cfg,
        project_confirmation=resolved_project_confirmation,
        project_tools=resolved_project_tools,
        project_general_purpose=resolved_project_gp,
        project_tool_result_cache=resolved_project_tool_result_cache,
        on_success=tuple(node.on_success),
        on_failure=tuple(node.on_failure),
    )


def default_tools_registry(
    tools: Mapping[str, ToolResource],
    import_failures: Iterable[ToolImportFailure],
    *,
    tools_dir: Path,
    project_root: Path,
) -> ManifestToolRegistry:
    """Registry over the compiled project's tools; a tool's module is imported when an agent first asks for it."""
    return ManifestToolRegistry(
        tools,
        import_failures,
        tools_dir=tools_dir,
        packages_dir=packages_base_dir(project_root),
    )
