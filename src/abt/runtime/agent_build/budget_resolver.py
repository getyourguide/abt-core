"""Resolve and validate agent budget (model-call and token) settings from middleware declarations."""

from __future__ import annotations

from typing import Any, Literal

from abt.exceptions import BudgetConfigError
from abt.runtime.agent_build.types import AgentRole
from abt.runtime.agent_node import AgentNode
from abt.runtime.effective_config import _extract_mw_value


def delegation_recursion_explicit(node: AgentNode, delegation_overrides: dict[str, Any] | None) -> int | None:
    if delegation_overrides and delegation_overrides.get("recursion_limit") is not None:
        try:
            return max(1, int(delegation_overrides["recursion_limit"]))
        except (TypeError, ValueError):
            return node.recursion_limit
    return node.recursion_limit


def delegation_budget_explicit(
    delegation_overrides: dict[str, Any] | None,
    field: Literal["max_model_calls", "max_total_tokens"],
) -> int | None:
    if delegation_overrides and delegation_overrides.get(field) is not None:
        try:
            return max(1, int(delegation_overrides[field]))
        except (TypeError, ValueError):
            return None
    return None


def resolve_agent_budgets(
    *,
    role: AgentRole,
    middleware_declarations: list[dict[str, Any]],
    delegation_overrides: dict[str, Any] | None = None,
) -> tuple[int | None, int | None]:
    """Resolve model-call and token caps from middleware declarations.

    Supervisors: read from their own middleware_declarations.
    Subagents: explicit delegation_override → their own middleware_declarations → no cap.
    """
    if role in ("leaf_subagent", "delegation_subagent"):
        explicit_mmc = delegation_budget_explicit(delegation_overrides, "max_model_calls")
        explicit_mtt = delegation_budget_explicit(delegation_overrides, "max_total_tokens")
        sub_mmc = explicit_mmc or _extract_mw_value(middleware_declarations, "model_call_limit", "max_model_calls")
        sub_mtt = explicit_mtt or _extract_mw_value(middleware_declarations, "token_budget", "max_total_tokens")
        return (max(1, int(sub_mmc)) if sub_mmc is not None else None), (
            max(1, int(sub_mtt)) if sub_mtt is not None else None
        )

    mmc = _extract_mw_value(middleware_declarations, "model_call_limit", "max_model_calls")
    mtt = _extract_mw_value(middleware_declarations, "token_budget", "max_total_tokens")
    return (max(1, int(mmc)) if mmc is not None else None), (max(1, int(mtt)) if mtt is not None else None)


def validate_subagent_budgets(
    *,
    parent_name: str,
    parent_max_total_tokens: int | None,
    subagent_name: str,
    subagent_middleware_declarations: list[dict[str, Any]],
    delegation_overrides: dict[str, Any] | None = None,
) -> None:
    _, sub_tokens = resolve_agent_budgets(
        role="leaf_subagent",
        middleware_declarations=subagent_middleware_declarations,
        delegation_overrides=delegation_overrides,
    )
    if parent_max_total_tokens is not None and sub_tokens is not None:
        if int(sub_tokens) > int(parent_max_total_tokens):
            raise BudgetConfigError(
                f"Agent {subagent_name!r}: max_total_tokens={sub_tokens} "
                f"exceeds parent {parent_name!r} max_total_tokens={parent_max_total_tokens}. "
                f"Lower the subagent cap or raise the parent's token_budget middleware.",
                hint="Subagent token spend rolls into the parent budget when the parent has a token cap.",
            )
