"""Register built-in static rules on :data:`default_registry` (idempotent)."""

from __future__ import annotations

from abt.doctor import extended_rules as ext
from abt.doctor import rules as core
from abt.doctor.registry import DoctorStaticRule, default_registry

_RULE_IDS_ORDERED: tuple[tuple[str, DoctorStaticRule], ...] = (
    ("missing_guardrails", core.rule_missing_guardrails),
    ("compaction_trigger_exceeds_model_window", core.rule_compaction_trigger_exceeds_model_window),
    ("reasoning_effort_outside_model_profile", core.rule_reasoning_effort_outside_model_profile),
    ("missing_provider_extra", core.rule_missing_provider_extra),
    ("circular_delegation", ext.rule_circular_delegation),
    ("deep_delegation", core.rule_deep_delegation),
    ("context_bloat", core.rule_context_bloat),
    ("tool_prompt_mismatch", core.rule_tool_prompt_mismatch),
    ("empty_description", core.rule_empty_description),
    ("access_private_dispatch_reminder", core.rule_access_private_dispatch_reminder),
    ("duplicate_tool_names", ext.rule_duplicate_tool_names),
    ("high_temperature_with_tools", ext.rule_high_temperature_with_tools),
    ("aggressive_prompt_language", ext.rule_aggressive_prompt_language),
    ("thinking_budget_tokens_deprecated", ext.rule_thinking_budget_tokens_deprecated),
    ("unbounded_retry_language", ext.rule_unbounded_retry_language),
    ("confusable_subagents", ext.rule_confusable_subagents),
    ("handler_refs_resolved", ext.rule_handler_refs_resolved),
    ("blocked_package_write_specs", ext.rule_blocked_package_write_specs),
    ("package_abt_core_incompatible", ext.rule_package_abt_core_incompatible),
    ("invalid_package_tool_specs", ext.rule_invalid_package_tool_specs),
    ("package_mcp_duplication", ext.rule_package_mcp_duplication),
    ("package_missing_credentials", ext.rule_package_missing_credentials),
)


#: Rules that resolve the model through the active profile and say nothing when there is none.
MODEL_AWARE_RULES: tuple[str, ...] = (
    "missing_provider_extra",
    "context_bloat",
    "compaction_trigger_exceeds_model_window",
    "reasoning_effort_outside_model_profile",
    "aggressive_prompt_language",
    "thinking_budget_tokens_deprecated",
)


def ensure_static_rules_registered() -> None:
    """Populate ``default_registry`` with built-ins if they are missing."""
    reg = default_registry
    existing = {registered.rule_id for registered in reg.rules()}
    for rule_id, fn in _RULE_IDS_ORDERED:
        if rule_id not in existing:
            reg.register(rule_id, fn)


__all__ = ["MODEL_AWARE_RULES", "ensure_static_rules_registered"]
