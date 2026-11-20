"""Build Deep Agents delegation graph entries (CompiledSubAgent trees)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from deepagents.middleware.subagents import CompiledSubAgent

from abt.log import get_logger
from abt.project import ProjectConfig
from abt.runtime.agent_build.agent_config import (
    _resolve_middleware_declarations,
    few_shot_kw,
    resolve_agent_config,
)
from abt.runtime.agent_build.background_subagent import BackgroundSubagent
from abt.runtime.agent_build.budget_resolver import (
    delegation_recursion_explicit,
    resolve_agent_budgets,
    validate_subagent_budgets,
)
from abt.runtime.agent_build.feature_settings import resolve_expose_fs_tools, select_system_prompt
from abt.runtime.agent_build.timeout_resolver import resolve_agent_timeouts, validate_subagent_timeouts
from abt.runtime.agent_node import AgentNode
from abt.runtime.effective_config import resolve_subagent_mode, resolve_subagent_recursion_limit
from abt.runtime.tooling_resolver import ToolingResolver

logger = get_logger(__name__)


def _dispatch_entry(compiled: CompiledSubAgent, mode: str) -> CompiledSubAgent | BackgroundSubagent:
    """Apply the resolved dispatch *mode*: ``async`` → background marker, ``fork`` → deepagents fork spec."""
    if mode == "async":
        return BackgroundSubagent(compiled)
    if mode == "fork":
        return {**compiled, "mode": "fork"}
    return compiled


def max_delegation_depth() -> int:
    from abt.infra.config.settings import get_settings

    return max(1, get_settings().max_delegation_depth)


async def build_subagent_from_node(
    *,
    node: AgentNode,
    resolver: ToolingResolver,
    run_results_dir: Path,
    project_root: Path,
    project_confirmation: dict[str, Any] | None = None,
    project_tools: dict[str, Any] | None = None,
    project_general_purpose: bool | None = None,
    project_config: ProjectConfig | None = None,
    model_id_override: str | None = None,
    temperature_override: float | None = None,
    runtime_no_file_tools_prompt_by_name: dict[str, str] | None = None,
    delegation_overrides: dict[str, Any] | None = None,
) -> CompiledSubAgent | BackgroundSubagent:
    """Build one leaf subagent as :class:`CompiledSubAgent` with a bounded ``recursion_limit``."""
    from abt.runtime import create_agent_from_config

    sub_t = await resolver.resolve(
        node,
        agent_label=node.name,
        role="subagent",
        skill_run_results_dir=run_results_dir,
        run_results_dir=run_results_dir,
        few_shot_bodies=[],
    )
    sub_tools = sub_t.tools
    skills, allow = sub_t.skills, sub_t.skill_allowlist

    prompt = select_system_prompt(
        node,
        has_file_tools=resolve_expose_fs_tools(node, "leaf_subagent"),
        runtime_no_file_tools_prompt=(
            runtime_no_file_tools_prompt_by_name.get(node.name) if runtime_no_file_tools_prompt_by_name else None
        ),
    )

    explicit = delegation_recursion_explicit(node, delegation_overrides)
    sub_lim = resolve_subagent_recursion_limit(
        explicit_limit=explicit,
        project_root=project_root,
        project_config=project_config,
        agent_name=node.name,
    )
    inner_cfg = resolve_agent_config(
        node,
        role="leaf_subagent",
        system_prompt=prompt,
        tools=sub_tools,
        few_shots=[],
        skills=skills,
        skill_allowlist=allow,
        recursion_limit=sub_lim,
        project_root=project_root,
        project_config=project_config,
        project_confirmation=project_confirmation,
        project_tools=project_tools,
        project_general_purpose=project_general_purpose,
        project_tool_result_cache=project_config.tool_result_cache if project_config else None,
        model_id_override=model_id_override,
        temperature_override=temperature_override,
        delegation_overrides=delegation_overrides,
    )

    runnable = create_agent_from_config(inner_cfg, run_results_dir=run_results_dir)
    bind = getattr(runnable, "with_config", None)
    if bind is not None:
        # Subagent graphs must not roll parent task credits into their own token cap.
        runnable = bind(configurable={"_abt_subagent_credits_owner": False})
    logger.info(
        "Built leaf subagent %r: tools=%d skills=%d recursion_limit=%d",
        node.name,
        len(sub_tools),
        len(skills),
        sub_lim,
    )
    compiled: CompiledSubAgent = {
        "name": node.name,
        "description": node.description,
        "runnable": runnable,
    }
    mode = resolve_subagent_mode(
        explicit_mode=(delegation_overrides or {}).get("mode"),
        project_root=project_root,
        project_config=project_config,
        agent_name=node.name,
    )
    return _dispatch_entry(compiled, mode)


async def build_delegation_entry(
    dep_name: str,
    dep_node: AgentNode,
    dep_overrides: dict[str, Any],
    budget: int | None,
    *,
    nodes: dict[str, AgentNode],
    nesting_level: int,
    resolver: ToolingResolver,
    run_results_dir: Path,
    pre_loaded_few_shots_by_name: dict[str, list[str]] | None,
    package_root: Path,
    abt_project_root: Path,
    default_run_results_dir: Path,
    project_confirmation: dict[str, Any] | None = None,
    project_tools: dict[str, Any] | None = None,
    project_general_purpose: bool | None = None,
    project_config: ProjectConfig | None = None,
    runtime_no_file_tools_prompt_by_name: dict[str, str] | None = None,
    parent_agent_name: str | None = None,
    parent_hard_timeout_seconds: float | None = None,
    parent_max_total_tokens: int | None = None,
) -> CompiledSubAgent | BackgroundSubagent:
    max_d = max_delegation_depth()
    if nesting_level > max_d:
        raise ValueError(
            f"Delegation nesting exceeds ABT_MAX_DELEGATION_DEPTH ({max_d}). "
            "Increase ABT_MAX_DELEGATION_DEPTH or reduce graph depth."
        )

    # Loom mode: remote — invoke over HTTP instead of building the agent locally.
    # No recursion, no MCP defs, no secrets: the producer owns the runtime.
    remote_spec = getattr(dep_node, "loom_remote", None)
    if remote_spec is not None:
        from abt.loom.remote_tool import build_remote_subagent_runnable

        logger.info("Wiring remote loom agent %r via %s", dep_name, remote_spec.endpoint)
        remote_mode = resolve_subagent_mode(
            explicit_mode=dep_overrides.get("mode"),
            project_root=abt_project_root,
            project_config=project_config,
            agent_name=dep_name,
        )
        if remote_mode in ("async", "fork"):
            logger.warning(
                "Subagent %r resolves to mode: %s, which is not supported for remote (loom) subagents "
                "— the entry will run sync (blocking, task text only) instead.",
                dep_name,
                remote_mode,
            )
        compiled: CompiledSubAgent = {
            "name": dep_node.name,
            "description": dep_node.description,
            "runnable": build_remote_subagent_runnable(remote_spec),
        }
        return compiled

    from abt.runtime.effective_config import resolve_project_config_for_agent

    scoped_cfg = resolve_project_config_for_agent(abt_project_root, dep_name)
    project_config = scoped_cfg
    project_confirmation = scoped_cfg.confirmation if project_confirmation is None else project_confirmation
    project_tools = scoped_cfg.tools if project_tools is None else project_tools
    project_general_purpose = (
        scoped_cfg.general_purpose_subagent if project_general_purpose is None else project_general_purpose
    )
    project_tool_result_cache = scoped_cfg.tool_result_cache

    _dep_mw = _resolve_middleware_declarations(dep_node, project_config)

    if parent_agent_name is not None:
        validate_subagent_timeouts(
            parent_name=parent_agent_name,
            parent_hard_timeout_seconds=parent_hard_timeout_seconds,
            subagent_node_name=dep_node.name,
            subagent_middleware_declarations=_dep_mw,
        )
        validate_subagent_budgets(
            parent_name=parent_agent_name,
            parent_max_total_tokens=parent_max_total_tokens,
            subagent_name=dep_node.name,
            subagent_middleware_declarations=_dep_mw,
            delegation_overrides=dep_overrides,
        )

    if budget == 0:
        logger.debug("Building leaf CompiledSubAgent %r (budget=0)", dep_name)
        return await build_subagent_from_node(
            node=dep_node,
            resolver=resolver,
            run_results_dir=run_results_dir,
            project_root=abt_project_root,
            project_confirmation=project_confirmation,
            project_tools=project_tools,
            project_general_purpose=project_general_purpose,
            project_config=project_config,
            model_id_override=dep_overrides.get("model_id"),
            temperature_override=dep_overrides.get("temperature"),
            runtime_no_file_tools_prompt_by_name=runtime_no_file_tools_prompt_by_name,
            delegation_overrides=dep_overrides,
        )

    dep_items = dep_node.iter_activates_items()
    if not dep_items:
        return await build_subagent_from_node(
            node=dep_node,
            resolver=resolver,
            run_results_dir=run_results_dir,
            project_root=abt_project_root,
            project_confirmation=project_confirmation,
            project_tools=project_tools,
            project_general_purpose=project_general_purpose,
            project_config=project_config,
            model_id_override=dep_overrides.get("model_id"),
            temperature_override=dep_overrides.get("temperature"),
            runtime_no_file_tools_prompt_by_name=runtime_no_file_tools_prompt_by_name,
            delegation_overrides=dep_overrides,
        )

    logger.debug(
        "Building CompiledSubAgent %r nesting_level=%s budget=%s",
        dep_name,
        nesting_level,
        budget,
    )
    child_budget: int | None = None if budget is None else budget - 1
    _, dep_hard = resolve_agent_timeouts(middleware_declarations=_dep_mw)
    _, dep_max_total_tokens = resolve_agent_budgets(
        role="delegation_subagent",
        middleware_declarations=_dep_mw,
        delegation_overrides=dep_overrides,
    )

    inner_subagents: list[CompiledSubAgent | BackgroundSubagent] = []

    for ch_name, ch_over in dep_items:
        ch_node = nodes.get(ch_name)
        if ch_node is None:
            logger.warning(
                "Unknown subagents key '%s' for agent '%s' — skipping",
                ch_name,
                dep_name,
            )
            continue
        ent = await build_delegation_entry(
            ch_name,
            ch_node,
            ch_over,
            child_budget,
            nodes=nodes,
            nesting_level=nesting_level + 1,
            resolver=resolver,
            run_results_dir=run_results_dir,
            pre_loaded_few_shots_by_name=pre_loaded_few_shots_by_name,
            package_root=package_root,
            abt_project_root=abt_project_root,
            default_run_results_dir=default_run_results_dir,
            runtime_no_file_tools_prompt_by_name=runtime_no_file_tools_prompt_by_name,
            parent_agent_name=dep_name,
            parent_hard_timeout_seconds=dep_hard,
            parent_max_total_tokens=dep_max_total_tokens,
        )
        inner_subagents.append(ent)

    few_fb = few_shot_kw(pre_loaded_few_shots_by_name, dep_name)
    inner_t = await resolver.resolve(
        dep_node,
        agent_label=dep_name,
        skill_run_results_dir=default_run_results_dir,
        run_results_dir=run_results_dir,
        few_shot_bodies=few_fb,
    )
    inner_skills = inner_t.skills
    inner_allow = inner_t.skill_allowlist
    few_shots_msgs = inner_t.few_shots
    dep_tools = inner_t.tools

    inner_prompt = select_system_prompt(
        dep_node,
        has_file_tools=resolve_expose_fs_tools(dep_node, "delegation_subagent"),
        runtime_no_file_tools_prompt=(
            runtime_no_file_tools_prompt_by_name.get(dep_node.name) if runtime_no_file_tools_prompt_by_name else None
        ),
    )
    model_id = dep_overrides.get("model_id")
    _raw_temp = dep_overrides.get("temperature")
    try:
        temperature = float(_raw_temp) if _raw_temp is not None else None
    except (TypeError, ValueError):
        temperature = None

    from abt.runtime import create_agent_from_config

    inner_explicit = delegation_recursion_explicit(dep_node, dep_overrides)
    inner_sub_lim = resolve_subagent_recursion_limit(
        explicit_limit=inner_explicit,
        project_root=abt_project_root,
        project_config=project_config,
        agent_name=dep_name,
    )
    inner_cfg = resolve_agent_config(
        dep_node,
        role="delegation_subagent",
        name=dep_name,
        system_prompt=inner_prompt,
        tools=dep_tools,
        few_shots=few_shots_msgs,
        skills=inner_skills,
        skill_allowlist=inner_allow,
        subagents=inner_subagents,
        recursion_limit=inner_sub_lim,
        project_root=abt_project_root,
        project_config=project_config,
        project_confirmation=project_confirmation,
        project_tools=project_tools,
        project_general_purpose=project_general_purpose,
        project_tool_result_cache=project_tool_result_cache,
        model_id_override=model_id,
        temperature_override=temperature,
        delegation_overrides=dep_overrides,
    )
    inner_runnable = create_agent_from_config(inner_cfg, run_results_dir=run_results_dir)
    bind = getattr(inner_runnable, "with_config", None)
    if bind is not None:
        inner_runnable = bind(configurable={"_abt_subagent_credits_owner": False})
    compiled: CompiledSubAgent = {
        "name": dep_node.name,
        "description": dep_node.description,
        "runnable": inner_runnable,
    }
    logger.info(
        "Built delegation entry %r: nesting_level=%d inner_subagents=%d",
        dep_name,
        nesting_level,
        len(inner_subagents),
    )
    mode = resolve_subagent_mode(
        explicit_mode=dep_overrides.get("mode"),
        project_root=abt_project_root,
        project_config=project_config,
        agent_name=dep_name,
    )
    return _dispatch_entry(compiled, mode)
