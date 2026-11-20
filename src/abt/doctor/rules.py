"""Static (no-LLM) doctor rules — implementations; register via static_rules.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

from abt.artifacts.compile_workflow import resource_to_node
from abt.doctor.models import DoctorFinding
from abt.doctor.registry import DoctorRuleContext
from abt.runtime.effective_config import _extract_mw_value

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource

from abt.infra.extras import install_command, missing_provider_package
from abt.infra.token_estimator import estimate_tokens

# Share of the model's context window the *static* prompt may take before little room is left for
# tool results and history (Anthropic: aim for the smallest set of high-signal tokens).
_CONTEXT_BLOAT_WINDOW_FRACTION = 0.25


def rule_missing_guardrails(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when tool-using agents lack wall-clock or model-call caps via middleware."""
    tools = resource.tools or []
    if not tools:
        return []

    from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations

    node = resource_to_node(resource, ctx.project_root)
    project_config = ctx.manifest.project_config.for_agent(resource.name)
    mw = _resolve_middleware_declarations(node, project_config)
    has_timeout = (
        _extract_mw_value(mw, "run_timeout", "graceful_timeout_seconds") is not None
        or _extract_mw_value(mw, "run_timeout", "hard_timeout_seconds") is not None
    )
    has_call_cap = (
        _extract_mw_value(mw, "model_call_limit", "max_model_calls") is not None
        or _extract_mw_value(mw, "token_budget", "max_total_tokens") is not None
    )
    if has_timeout or has_call_cap:
        return []

    n_tools = len(tools)
    return [
        DoctorFinding(
            agent=resource.name,
            rule="missing_guardrails",
            severity="warning",
            message=(
                f"No run_timeout, model_call_limit or token_budget middleware is set "
                f"(agent has {n_tools} tool(s)). "
                "Runs can loop until LangGraph recursion_limit."
            ),
            tip=(
                "Add run_timeout, model_call_limit and/or token_budget middleware in agent frontmatter "
                "or abt.yaml config.middleware."
            ),
        )
    ]


def _max_delegation_edges(resource: AgentResource, ctx: DoctorRuleContext) -> int:
    """Longest chain length (edges) following activates within the manifest."""
    agents = ctx.manifest.agents

    def longest(name: str, stack: frozenset[str]) -> int:
        if name in stack:
            return 0
        ar = agents.get(name)
        if ar is None:
            return 0
        deps = [d.name for d in (ar.activates or []) if d.name in agents]
        if not deps:
            return 0
        next_stack = stack | {name}
        return 1 + max(longest(d, next_stack) for d in deps)

    return longest(resource.name, frozenset())


def rule_deep_delegation(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when activates chains exceed *max_depth* edges."""
    edges = _max_delegation_edges(resource, ctx)
    max_depth = ctx.max_delegation_depth
    if edges <= max_depth:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="deep_delegation",
            severity="warning",
            message=f"Delegation depth is {edges} edges (threshold: {max_depth}).",
            tip="Flatten the agent DAG or reduce subagent chains.",
        )
    ]


def _model_max_input_tokens(resource: AgentResource) -> int | None:
    """The agent's own model's resolvable context window, or ``None`` when it cannot be resolved.

    Same silent no-op as the other model-aware rules: no active profile, missing credentials or an
    unrecognized model id must not make a static check fail.
    """
    try:
        from abt.llm_providers import create_model
        from abt.runtime_context import get_profile

        model = create_model(get_profile(), model_id=resource.model_id or None)
    except Exception:
        return None
    profile = getattr(model, "profile", None)
    max_input = profile.get("max_input_tokens") if isinstance(profile, dict) else None
    return int(max_input) if isinstance(max_input, int | float) and max_input > 0 else None


def rule_missing_provider_extra(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Error when the agent's model provider needs an extra that is not installed (the run would fail on it)."""
    del ctx
    try:
        from abt.llm_providers import model_provider
        from abt.runtime_context import get_profile

        provider = model_provider(get_profile(), model_id=resource.model_id or None)
    except Exception:
        return []
    missing = missing_provider_package(provider)
    if missing is None:
        return []
    package, extra = missing
    return [
        DoctorFinding(
            agent=resource.name,
            rule="missing_provider_extra",
            severity="error",
            message=f"Model provider {provider!r} needs the {extra!r} extra (package {package!r}), which is not installed.",
            tip=f"Install it with: {install_command(extra)}",
        )
    ]


def rule_context_bloat(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when the static prompt takes a large share of the agent's own model window."""
    del ctx
    window = _model_max_input_tokens(resource)
    if window is None:
        return []
    # ``runtime_system_prompt`` is what is sent: large ``context.*()`` content is a file pointer there, whereas
    # ``system_prompt`` (the manifest snapshot) inlines all of it and would flag context that is loaded on demand.
    prompt = resource.runtime_system_prompt or resource.system_prompt or ""
    approx_tokens = estimate_tokens("\n".join([prompt, *(resource.few_shots or [])]))
    if approx_tokens < window * _CONTEXT_BLOAT_WINDOW_FRACTION:
        return []
    pct = int(100 * approx_tokens / window)
    return [
        DoctorFinding(
            agent=resource.name,
            rule="context_bloat",
            severity="warning",
            message=(
                f"Static prompt + few-shots are large (~{approx_tokens:,} tokens est., "
                f"~{pct}% of this model's {window:,}-token context window)."
            ),
            tip="Shorten the system prompt or move reference text into context files loaded on demand.",
        )
    ]


def rule_tool_prompt_mismatch(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when tools are configured but no tool name appears in the system prompt."""
    del ctx
    tools = resource.tools or []
    if not tools:
        return []

    blob = (resource.system_prompt or "").lower()
    for t in tools:
        if t and t.lower() in blob:
            return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="tool_prompt_mismatch",
            severity="warning",
            message="Tools are enabled but no tool name appears in the system prompt.",
            tip="Mention each tool by name and describe when to use it so the model can route correctly.",
        )
    ]


def rule_access_private_dispatch_reminder(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Remind that access: private fences activation edges only, not direct dispatch."""
    del ctx
    if resource.access != "private":
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="access_private_dispatch_reminder",
            severity="info",
            message=(
                f"{resource.name!r} is access: private, but `abt run -s {resource.name}` still runs "
                "it directly — access/group gate fences subagents: edges only, never the CLI entrypoint."
            ),
            tip="Don't treat access: private as a security boundary for direct `abt run`.",
        )
    ]


def rule_empty_description(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn on a very short description when other agents delegate to this one (it is the routing signal)."""
    desc = (resource.description or "").strip()
    if len(desc) >= 10:
        return []
    is_delegation_target = any(
        ref.name == resource.name for other in ctx.manifest.agents.values() for ref in other.activates or []
    )
    if not is_delegation_target:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="empty_description",
            severity="warning",
            message=f"Description is very short ({len(desc)} chars) and other agents delegate to this one.",
            tip="Write a clear one-line description of what this agent does; callers pick subagents by it.",
        )
    ]


def rule_compaction_trigger_exceeds_model_window(
    resource: AgentResource, ctx: DoctorRuleContext
) -> list[DoctorFinding]:
    """Warn when a configured compaction ``trigger`` would be clamped down at runtime.

    Reuses the exact same check ``build_compaction_middleware`` applies (see
    ``_clamp_to_model_window``): builds the agent's own model from the already-active
    profile and compares its resolvable ``max_input_tokens`` against ``trigger``. Any
    failure to resolve a model (no active profile, missing credentials, unrecognized
    model id) is a silent no-op here too, same as at runtime.
    """
    from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations

    node = resource_to_node(resource, ctx.project_root)
    project_config = ctx.manifest.project_config.for_agent(resource.name)
    mw = _resolve_middleware_declarations(node, project_config)
    compaction_cfg = next((entry["compaction"] for entry in mw if isinstance(entry.get("compaction"), dict)), None)
    if compaction_cfg is None:
        return []

    from abt.infra.compaction import _clamp_to_model_window
    from abt.middleware.registry import get_middleware_factory, parse_middleware_config

    try:
        settings = parse_middleware_config("compaction", compaction_cfg, get_middleware_factory("compaction"))
    except ValueError:
        return []  # `abt compile` reports invalid middleware config
    try:
        from abt.llm_providers import create_model
        from abt.runtime_context import get_profile

        model = create_model(get_profile(), model_id=settings.model_id or resource.model_id or None)
    except Exception:
        return []

    clamped = _clamp_to_model_window(settings.trigger, model)
    if clamped >= settings.trigger:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="compaction_trigger_exceeds_model_window",
            severity="warning",
            message=(
                f"compaction trigger={settings.trigger:,} exceeds this agent's model's resolvable "
                f"context window; it will be clamped down to {clamped:,} tokens at runtime."
            ),
            tip="Lower `trigger` in the compaction middleware config, or use a model with a larger context window.",
        )
    ]


def rule_reasoning_effort_outside_model_profile(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when the agent's ``reasoning_effort`` is not a level its model's profile declares.

    The effort is the one the runtime would send (same resolved ``model_kwargs``, ``profiles.providers``
    aliases applied). The model is built *without* it, since some integrations (Bedrock) reject an
    unsupported level at construction, and its LangChain profile is read for the declared levels.
    Advisory only: profiles come from provider-side registries that lag new models, so a model whose
    profile declares no levels is never flagged, and any failure to resolve the model (no active
    profile, missing credentials, unrecognized id) is a silent no-op.
    """
    from abt.runtime.agent_build.agent_config import _resolve_model_kwargs

    node = resource_to_node(resource, ctx.project_root)
    agent_kwargs = _resolve_model_kwargs(node, ctx.manifest.project_config.for_agent(resource.name))
    model_id = resource.model_id or None
    try:
        from abt.llm_providers import create_model, effective_model_kwargs
        from abt.runtime_context import get_profile

        profile = get_profile()
        effective = effective_model_kwargs(profile, model_id=model_id, extra_model_kwargs=agent_kwargs or None)
        # ``effort`` is ChatAnthropic's alias for ``reasoning_effort`` and wins when both are set.
        keys = [key for key in ("effort", "reasoning_effort") if effective.get(key)]
        if not keys:
            return []
        effort = effective[keys[0]]
        model = create_model(profile, model_id=model_id, extra_model_kwargs={**agent_kwargs, **dict.fromkeys(keys)})
    except Exception:
        return []

    levels = list((getattr(model, "profile", None) or {}).get("reasoning_effort_levels") or [])
    if not levels or effort in levels:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="reasoning_effort_outside_model_profile",
            severity="warning",
            message=(
                f"reasoning_effort={effort!r} is not among the levels this agent's model profile declares "
                f"({', '.join(levels)}); the provider may reject it or map it differently."
            ),
            tip="Pick a declared level, or ignore this if the model is newer than its profile data.",
        )
    ]


__all__ = [
    "rule_access_private_dispatch_reminder",
    "rule_compaction_trigger_exceeds_model_window",
    "rule_context_bloat",
    "rule_deep_delegation",
    "rule_empty_description",
    "rule_missing_guardrails",
    "rule_reasoning_effort_outside_model_profile",
    "rule_tool_prompt_mismatch",
]
