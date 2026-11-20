"""LLM-assisted routing: pick agent and wiring before ``abt run``."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from abt.artifacts import WritableManifest
from abt.infra.llm.llm_helpers import (
    ainvoke_structured,
    truncate_text,
)
from abt.llm_providers import create_model
from abt.log import get_logger
from abt.runtime_context import get_profile
from abt.selector import SelectedAgent

logger = get_logger(__name__)

_MAX_ROUTING_CATALOG_DESC_CHARS = 400


class RoutingStrategy(StrEnum):
    """How to execute the chosen entity."""

    AGENT_DELEGATED = "agent_delegated"
    AGENT_ISOLATED = "agent_isolated"


_STRATEGY_ALIASES: dict[str, RoutingStrategy] = {
    "agent_delegated": RoutingStrategy.AGENT_DELEGATED,
    "delegated": RoutingStrategy.AGENT_DELEGATED,
    "agent_delegation": RoutingStrategy.AGENT_DELEGATED,
    "agent_isolated": RoutingStrategy.AGENT_ISOLATED,
    "isolated": RoutingStrategy.AGENT_ISOLATED,
}


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    """Single routing outcome from the fast pre-call."""

    strategy: RoutingStrategy
    name: str
    reason: str


@dataclass(frozen=True, slots=True)
class RoutingExecutionPlan:
    """Maps a decision to CLI execution (selected agent)."""

    selected: SelectedAgent | None


class RoutingLLMOutput(BaseModel):
    """Structured routing response from the LLM."""

    strategy: str
    name: str
    reason: str = ""


def _truncate_desc(desc: str, max_chars: int = _MAX_ROUTING_CATALOG_DESC_CHARS) -> str:
    return truncate_text(desc, max_chars)


def _parse_strategy_token(raw: object) -> RoutingStrategy | None:
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower().replace(" ", "_")
    return _STRATEGY_ALIASES.get(key)


def normalize_routing_decision(
    data: dict[str, Any],
    manifest: WritableManifest,
) -> RoutingDecision | None:
    """Validate strategy and name against the manifest."""
    strat = _parse_strategy_token(data.get("strategy"))
    if strat is None:
        logger.warning("[ROUTING] Missing/invalid strategy: %s", data.get("strategy"))
        return None
    name_raw = data.get("name")
    if not isinstance(name_raw, str) or not name_raw.strip():
        return None
    name = name_raw.strip()
    if name not in manifest.agents:
        logger.warning("[ROUTING] Unknown agent name %r", name)
        return None
    reason_raw = data.get("reason", "")
    reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
    return RoutingDecision(strategy=strat, name=name, reason=reason or "(no reason given)")


ROUTING_SYSTEM_PROMPT_RUN = """You are a routing assistant for an AI agent platform.
The user describes a task. Pick the single best agent and execution strategy.

Return a JSON object with keys:
- "strategy": one of "agent_delegated", "agent_isolated"
- "name": exact agent name from catalog
- "reason": one sentence

Rules:
- Use agent_delegated for tasks that benefit from upstream dependencies when has_deps is true.
- Use agent_isolated for simple tasks or when has_deps is false (leaf agents).
"""

ROUTING_USER_TEMPLATE = """## User task
{query}

{catalog}
"""


def build_routing_catalog(manifest: WritableManifest) -> str:
    """Agents with topology hints. Excludes not-runnable agents: a selective
    ``-s`` compile leaves some agents unrendered, and routing to one would only fail
    downstream with ``E_AGENT_NOT_COMPILED``.
    """
    parts: list[str] = []
    routable = sorted(n for n, ar in manifest.agents.items() if ar.is_runnable)
    if routable:
        lines: list[str] = []
        for i, name in enumerate(routable, start=1):
            ar = manifest.agents[name]
            has_deps = bool(ar.activates)
            tags = ", ".join(ar.tags) if ar.tags else "(none)"
            desc = _truncate_desc(ar.description)
            lines.append(f"{i}. {name} -- {desc}\n   has_deps: {str(has_deps).lower()}, tags: {tags}")
        parts.append("## Agents\nEach entry is one agent. Use the exact agent name in JSON.\n" + "\n".join(lines))
    return "\n\n".join(parts)


def maybe_route_without_llm(manifest: WritableManifest) -> RoutingDecision | None:
    """Skip the LLM when there is exactly one runnable agent."""
    agents = sorted(n for n, ar in manifest.agents.items() if ar.is_runnable)
    if len(agents) == 1:
        name = agents[0]
        ar = manifest.agents[name]
        has_deps = bool(ar.activates)
        strat = RoutingStrategy.AGENT_DELEGATED if has_deps else RoutingStrategy.AGENT_ISOLATED
        return RoutingDecision(
            strategy=strat,
            name=name,
            reason="only agent defined in this project",
        )
    return None


def routing_decision_to_execution_plan(decision: RoutingDecision) -> RoutingExecutionPlan:
    """Map a validated decision to agent execution.

    Execution always runs the agent's full upstream closure. ``decision.strategy`` changes only the preview label below.
    """
    return RoutingExecutionPlan(
        selected=SelectedAgent(name=decision.name),
    )


def routing_preview_target_and_kind(decision: RoutingDecision) -> tuple[str, str]:
    """CLI preview: ``(target_spec, kind)`` e.g. (``'foo'``, ``'Agent'``)."""
    return decision.name, "Agent"


async def route_query(
    query: str,
    manifest: WritableManifest,
) -> RoutingDecision:
    """One fast LLM call; validates output. Raises ``ValueError`` if routing fails."""
    task = (query or "").strip()
    if not task:
        raise ValueError("Routing query must be non-empty.")

    if not any(ar.is_runnable for ar in manifest.agents.values()):
        raise ValueError("Nothing to route: manifest has no runnable (compiled) agents.")

    shortcut = maybe_route_without_llm(manifest)
    if shortcut is not None:
        logger.info("[ROUTING] shortcut without LLM: %s %s", shortcut.strategy, shortcut.name)
        return shortcut

    catalog = build_routing_catalog(manifest)
    if not catalog.strip():
        raise ValueError("Routing catalog is empty.")

    profile = get_profile()
    model = create_model(profile)
    user_content = ROUTING_USER_TEMPLATE.format(query=task, catalog=catalog)
    messages = [
        SystemMessage(content=ROUTING_SYSTEM_PROMPT_RUN),
        HumanMessage(content=user_content),
    ]
    logger.info("[ROUTING] catalog chars=%d", len(catalog))
    structured = await ainvoke_structured(
        model, messages, RoutingLLMOutput, timeout_seconds=manifest.project_config.routing_timeout_seconds
    )
    obj = structured.model_dump()
    decision = normalize_routing_decision(obj, manifest)
    if decision is None:
        raise ValueError("Routing model returned an invalid strategy or agent name.")
    return decision


async def route_for_project(
    query: str,
    manifest: WritableManifest,
    *,
    project_root: str | Path,
    target: str | None,
    profiles_dir: str | None,
) -> RoutingDecision:
    """``--auto``: activate the project's profile in this context (routing calls the LLM), then route."""
    from abt.project_root import resolve_project_root
    from abt.runtime_context import activate_project

    activate_project(
        resolve_project_root(str(project_root)),
        profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
        target=target,
        publish_profile_env=True,
    )
    return await route_query(query, manifest)


__all__ = [
    "ROUTING_SYSTEM_PROMPT_RUN",
    "RoutingDecision",
    "RoutingExecutionPlan",
    "RoutingLLMOutput",
    "RoutingStrategy",
    "build_routing_catalog",
    "maybe_route_without_llm",
    "normalize_routing_decision",
    "route_for_project",
    "route_query",
    "routing_decision_to_execution_plan",
    "routing_preview_target_and_kind",
]
