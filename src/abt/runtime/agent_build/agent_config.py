"""Single choke point for :class:`~abt.runtime.AgentConfig` field resolution."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.project import ProjectConfig
from abt.runtime.agent_build.budget_resolver import resolve_agent_budgets
from abt.runtime.agent_build.feature_settings import (
    resolve_agent_confirmations,
    resolve_agent_runtimes,
    resolve_agent_tool_result_cache,
    resolve_expose_fs_tools,
    resolve_general_purpose_enabled,
    resolve_node_contract,
    resolve_offload_binary_content,
    resolve_strict_tools,
)
from abt.runtime.agent_build.timeout_resolver import resolve_agent_timeouts
from abt.runtime.agent_build.types import AgentRole
from abt.runtime.agent_node import AgentNode
from abt.runtime.effective_config import _extract_mw_value, resolve_subagent_timeout_seconds
from abt.runtime.tooling_resolver import FEW_SHOTS_LOAD_FROM_DISK

if TYPE_CHECKING:
    from abt.runtime import AgentConfig


def few_shot_kw(
    pre_loaded_few_shots_by_name: dict[str, list[str]] | None,
    agent_name: str,
) -> list[str] | Any:
    if pre_loaded_few_shots_by_name is None:
        return FEW_SHOTS_LOAD_FROM_DISK
    got = pre_loaded_few_shots_by_name.get(agent_name)
    return FEW_SHOTS_LOAD_FROM_DISK if got is None else got


def resolve_agent_config(
    node: AgentNode,
    *,
    role: AgentRole,
    system_prompt: str,
    tools: list[Any],
    few_shots: list[Any],
    skills: list[str],
    skill_allowlist: dict[str, frozenset[str]] | None,
    recursion_limit: int,
    project_root: Path,
    project_config: ProjectConfig | None,
    project_confirmation: dict[str, Any] | None,
    project_tools: dict[str, Any] | None,
    project_general_purpose: bool | None,
    project_tool_result_cache: dict[str, Any] | None = None,
    name: str | None = None,
    subagents: list[Any] | None = None,
    model_id_override: str | None = None,
    temperature_override: float | None = None,
    model_kwargs_override: dict[str, Any] | None = None,
    on_success: tuple[Any, ...] | None = None,
    on_failure: tuple[Any, ...] | None = None,
    delegation_overrides: dict[str, Any] | None = None,
) -> AgentConfig:
    """Single choke point for :class:`~abt.runtime.AgentConfig` field resolution.

    All three build sites (supervisor, leaf subagent, delegation subagent) must
    call this function so inheritance rules and resolved fields stay consistent.
    Guardrail budgets and timeouts are read from middleware_declarations.
    """
    from abt.runtime import AgentConfig

    strict_tools = resolve_strict_tools(False, project_root=project_root)
    offload_binary_content = resolve_offload_binary_content(project_root=project_root)

    resolved_model_kwargs = _resolve_model_kwargs(
        node,
        project_config,
        temperature_override=temperature_override,
        model_kwargs_override=model_kwargs_override,
    )
    effective_model_id = model_id_override if model_id_override is not None else node.model_id
    middleware_declarations = _resolve_middleware_declarations(node, project_config)

    max_model_calls, max_total_tokens = resolve_agent_budgets(
        role=role,
        middleware_declarations=middleware_declarations,
        delegation_overrides=delegation_overrides,
    )
    # Subagents must not inherit abt.yaml budget caps meant for the supervisor.
    # Strip inherited entries and replace with the resolved subagent caps (or nothing if uncapped).
    middleware_declarations = _inject_subagent_budget_middleware(
        middleware_declarations, max_model_calls, max_total_tokens, role
    )

    graceful_timeout_seconds, hard_timeout_seconds = resolve_agent_timeouts(
        middleware_declarations=middleware_declarations
    )

    return AgentConfig(
        name=name if name is not None else node.name,
        origin=getattr(node, "_loom_origin", "local"),
        system_prompt=system_prompt,
        few_shots=few_shots,
        tools=tools,
        subagents=[] if subagents is None else subagents,
        skills=skills,
        skill_allowlist=skill_allowlist,
        model_id=effective_model_id,
        model_kwargs=resolved_model_kwargs,
        recursion_limit=recursion_limit,
        graceful_timeout_seconds=graceful_timeout_seconds,
        synthesis_model=_resolve_synthesis_model(node, project_config),
        hard_timeout_seconds=hard_timeout_seconds,
        output_schema=resolve_node_contract(node),
        expose_fs_tools=resolve_expose_fs_tools(node, role),
        tool_confirmations=resolve_agent_confirmations(node, project_confirmation),
        tool_runtimes=resolve_agent_runtimes(node, tools, project_tools),
        general_purpose_enabled=resolve_general_purpose_enabled(node, project_general_purpose),
        strict_tools=strict_tools,
        offload_binary_content=offload_binary_content,
        on_success=(on_success or ()) if role == "supervisor" else (),
        on_failure=(on_failure or ()) if role == "supervisor" else (),
        tool_result_cache=resolve_agent_tool_result_cache(project_tool_result_cache),
        middleware_declarations=middleware_declarations,
        subagent_timeout_seconds=resolve_subagent_timeout_seconds(
            project_root=project_root,
            project_config=project_config,
            agent_name=node.name,
        ),
        meta=dict(node.meta),
        tags=list(node.tags),
    )


def _resolve_model_kwargs(
    node: AgentNode,
    project_config: ProjectConfig | None,
    *,
    temperature_override: float | None = None,
    model_kwargs_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge model_kwargs with shallow ``dict.update()`` semantics (last wins per key).

    Order (last wins): project.model_kwargs < agent.model_kwargs < agent.temperature
    < delegation model_kwargs_override < delegation temperature_override.

    The first-class ``temperature`` field always beats a ``model_kwargs.temperature``
    at the same layer because explicit fields express clearer user intent.
    """
    merged: dict[str, Any] = {}
    if project_config is not None and project_config.model_kwargs:
        merged.update(project_config.model_kwargs)
    if node.model_kwargs:
        merged.update(node.model_kwargs)
    if node.temperature is not None:
        merged["temperature"] = node.temperature
    if model_kwargs_override:
        merged.update(model_kwargs_override)
    if temperature_override is not None:
        merged["temperature"] = temperature_override
    return merged


_BUDGET_MW_NAMES = frozenset({"model_call_limit", "token_budget"})
# Middleware names that must come after budget caps.
_AFTER_BUDGET_MW = frozenset({"loop_detection", "rubric"})


def _to_pos_int(value: Any) -> int | None:
    """Parse *value* as a positive integer; return None on failure or if < 1."""
    try:
        v = int(value)
        return v if v >= 1 else None
    except (TypeError, ValueError):
        return None


def _replace_budget_middleware(
    declarations: list[dict[str, Any]],
    max_model_calls: int | None,
    max_total_tokens: int | None,
) -> list[dict[str, Any]]:
    """Strip existing budget middleware and splice in new caps before loop_detection/rubric."""
    stripped = [e for e in declarations if next(iter(e.keys())) not in _BUDGET_MW_NAMES]
    to_inject: list[dict[str, Any]] = []
    if max_model_calls is not None:
        to_inject.append({"model_call_limit": {"max_model_calls": max_model_calls}})
    if max_total_tokens is not None:
        to_inject.append({"token_budget": {"max_total_tokens": max_total_tokens}})
    if not to_inject:
        return stripped
    insert_at = next(
        (i for i, e in enumerate(stripped) if next(iter(e.keys())) in _AFTER_BUDGET_MW),
        len(stripped),
    )
    return stripped[:insert_at] + to_inject + stripped[insert_at:]


def _inject_subagent_budget_middleware(
    declarations: list[dict[str, Any]],
    max_model_calls: int | None,
    max_total_tokens: int | None,
    role: AgentRole,
) -> list[dict[str, Any]]:
    if role not in ("leaf_subagent", "delegation_subagent"):
        return declarations
    return _replace_budget_middleware(declarations, max_model_calls, max_total_tokens)


def _resolve_middleware_declarations(
    node: AgentNode,
    project_config: ProjectConfig | None,
    *,
    entry_middleware_override: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve middleware declarations with inheritance (lower layers override higher).

    Inheritance chain: framework defaults → (workflow stage) → abt.yaml → entry agent's own frontmatter
    (inherited by its delegates as a default) → this agent's own frontmatter.
    Each layer merges entries by middleware name (same name = deep-merge config;
    unset fields keep the inherited value). ``enabled: false`` still removes an
    entry outright rather than merging. Entries not present in higher layers pass
    through from lower layers.

    ``{{ var() }}`` in every layer was already rendered at compile time (strict, honouring
    ``--vars``); ``{{ env_var() }}`` (kept verbatim in the manifest) resolves here.

    *entry_middleware_override* lets a caller outside an active dispatch
    (e.g. ``abt config show``, which has no :func:`~abt.runtime.effective_config.
    guardrail_context_scope` in effect) supply the entry agent's middleware directly
    instead of via the ambient :class:`~abt.runtime.effective_config.GuardrailContext`.
    """
    return _resolve_middleware_declarations_with_sources(
        node,
        project_config,
        entry_middleware_override=entry_middleware_override,
    )[0]


def _resolve_middleware_declarations_with_sources(
    node: AgentNode,
    project_config: ProjectConfig | None,
    *,
    entry_middleware_override: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Same resolution as :func:`_resolve_middleware_declarations`, plus per-entry provenance.

    Returns ``(resolved_stack, {middleware_name: source_label})`` — the sole
    orchestration path for the merge, so introspection (``abt config show
    --middleware``) can never drift from what actually runs.
    """
    from abt.exceptions import RuntimeExecutionError
    from abt.middleware.registry import order_middleware
    from abt.middleware.resolver import (
        framework_default_middleware,
        later_stage_middleware,
        merge_middleware_layers,
        parse_middleware_list,
    )
    from abt.runtime.base import get_project_root
    from abt.runtime.effective_config import get_guardrail_context

    base: list[dict[str, Any]] = []
    sources: dict[str, str] = {}

    def _apply_layer(raw: list[dict[str, Any]] | None, label: str) -> None:
        nonlocal base
        if raw is None:
            return
        parsed = parse_middleware_list(raw)
        if parsed is None:
            return
        for entry in parsed:
            name = next(iter(entry))
            config = entry[name] or {}
            if isinstance(config, dict) and config.get("enabled") is False:
                sources.pop(name, None)
            else:
                sources[name] = label
        base = merge_middleware_layers(base, parsed)

    ctx = get_guardrail_context()
    _apply_layer(framework_default_middleware(), "framework default")
    if ctx is not None and ctx.downstream_stage:
        _apply_layer(later_stage_middleware(), "workflow stage")
    _apply_layer(project_config.middleware if project_config is not None else None, "abt.yaml")

    entry_mw = (
        entry_middleware_override if entry_middleware_override is not None else (ctx.entry_middleware if ctx else None)
    )
    _apply_layer(entry_mw, "entry agent")

    agent_mw = getattr(node, "middleware", None)
    _apply_layer(agent_mw, "agent frontmatter")

    workflow_scope = ctx.token_budget_scope if ctx else None
    if workflow_scope and _extract_mw_value(parse_middleware_list(agent_mw), "token_budget", "scope") is None:
        # Only an existing entry is touched: without a cap a `token_budget` does nothing anyway.
        for entry in base:
            if "token_budget" in entry:
                entry["token_budget"] = {**(entry["token_budget"] or {}), "scope": workflow_scope}

    try:
        ordered = order_middleware(base, providers_dir=get_project_root() / "middlewares")
    except ValueError as exc:
        # Compile checks project + agent layers only; a delegate also inherits the entry agent's layer, so a
        # conflict can first appear here.
        raise RuntimeExecutionError(f"Agent {node.name!r}: {exc}", code="E_MIDDLEWARE_ORDERING") from exc
    return _resolve_middleware_env_vars(ordered), sources


def _resolve_middleware_env_vars(declarations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve the ``env_var()`` calls compile kept verbatim in middleware config (secrets stay
    out of the manifest); ``var()`` was already rendered at compile."""
    from abt.context.io_config_template import render_runtime_config_tree

    return render_runtime_config_tree(declarations, coerce_scalars=True)


def _resolve_synthesis_model(
    node: AgentNode,
    project_config: ProjectConfig | None,
) -> dict[str, Any] | None:
    """Resolve synthesis_model: agent frontmatter wins over project config."""
    agent_val = getattr(node, "synthesis_model", None)
    if isinstance(agent_val, dict):
        return agent_val
    if project_config is not None and isinstance(project_config.synthesis_model, dict):
        return project_config.synthesis_model
    return None
