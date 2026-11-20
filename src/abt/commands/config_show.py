"""Resolved guardrail stack for ``abt config show`` (dbt-style ``config show``)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from abt.artifacts.discovery import AgentDiscovery
from abt.project import ProjectConfig, ProjectContext
from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations
from abt.runtime.agent_node import AgentNode
from abt.runtime.effective_config import (
    _DEFAULT_HARD_GRACE_SECONDS,
    ConfigResolver,
    GuardrailContext,
    _extract_mw_value,
    resolve_scoped_project_config,
    resolve_top_level_agent_recursion_limit,
)


@dataclass(frozen=True, slots=True)
class GuardrailLine:
    key: str
    value: Any
    source: str


def _loop_detection_line(
    node: AgentNode,
    project_config: ProjectConfig,
    *,
    project_root: Path,
    guardrail_context: GuardrailContext,
) -> GuardrailLine:
    agent_mw = getattr(node, "middleware", None) or []
    has_in_agent = any("loop_detection" in e for e in agent_mw if isinstance(e, dict))
    project_mw = project_config.middleware or []
    has_in_project = any("loop_detection" in e for e in project_mw if isinstance(e, dict))

    if has_in_agent:
        source = f"agent middleware ({node.name})"
        enabled = True
    elif has_in_project:
        source = "abt.yaml config.middleware"
        enabled = True
    else:
        source = "not declared"
        enabled = False
    return GuardrailLine(key="loop_detection.enabled", value=enabled, source=source)


def _load_agent_nodes(*, project_root: Path) -> dict[str, AgentNode]:
    ctx = ProjectContext.from_root(project_root)
    return AgentDiscovery(agents_dir=ctx.agents_dir, base_dir=project_root).discover()


def _load_agent_node(agent_name: str, *, project_root: Path) -> AgentNode:
    nodes = _load_agent_nodes(project_root=project_root)
    if agent_name not in nodes:
        known = ", ".join(sorted(nodes)) or "(none)"
        raise ValueError(f"Unknown agent {agent_name!r}. Known: {known}")
    return nodes[agent_name]


def resolve_guardrail_lines(
    *,
    agent_name: str,
    project_root: Path | str,
) -> list[GuardrailLine]:
    """Resolve guardrails for *agent_name*."""
    root = Path(project_root).resolve()
    agent = agent_name.strip()
    node = _load_agent_node(agent, project_root=root)
    guardrail_context = GuardrailContext(agent_name=agent)
    project_config = resolve_scoped_project_config(root, guardrail_context) or ProjectConfig.from_abt_yaml(root)
    mw = _resolve_middleware_declarations(node, project_config)

    def _mw_source(mw_name: str, key: str) -> str:
        agent_mw = getattr(node, "middleware", None) or []
        if _extract_mw_value(agent_mw, mw_name, key) is not None:
            return f"agent frontmatter ({agent_name})"
        proj_mw = project_config.middleware or [] if project_config is not None else []
        if _extract_mw_value(proj_mw, mw_name, key) is not None:
            return "abt.yaml config.middleware"
        return "not set"

    graceful = _extract_mw_value(mw, "run_timeout", "graceful_timeout_seconds")
    hard_explicit = _extract_mw_value(mw, "run_timeout", "hard_timeout_seconds")
    try:
        hard = (
            hard_explicit
            if hard_explicit is not None
            else (float(graceful) + _DEFAULT_HARD_GRACE_SECONDS if graceful is not None else None)
        )
    except (TypeError, ValueError):
        hard = None
    mmc = _extract_mw_value(mw, "model_call_limit", "max_model_calls")
    mtt = _extract_mw_value(mw, "token_budget", "max_total_tokens")
    recursion = resolve_top_level_agent_recursion_limit(
        node=node,
        project_root=root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    )

    return [
        GuardrailLine(
            key="run_timeout.graceful_timeout_seconds",
            value=graceful,
            source=_mw_source("run_timeout", "graceful_timeout_seconds"),
        ),
        GuardrailLine(
            key="run_timeout.hard_timeout_seconds",
            value=hard,
            source="derived (graceful + 60s)"
            if hard is not None and hard_explicit is None
            else _mw_source("run_timeout", "hard_timeout_seconds"),
        ),
        GuardrailLine(
            key="model_call_limit.max_model_calls",
            value=mmc,
            source=_mw_source("model_call_limit", "max_model_calls"),
        ),
        GuardrailLine(
            key="token_budget.max_total_tokens",
            value=mtt,
            source=_mw_source("token_budget", "max_total_tokens"),
        ),
        GuardrailLine(
            key="recursion_limit",
            value=recursion,
            source=f"agent frontmatter ({agent_name})" if node.recursion_limit is not None else "abt.yaml / default",
        ),
        _loop_detection_line(
            node,
            project_config,
            project_root=root,
            guardrail_context=guardrail_context,
        ),
    ]


def format_guardrail_lines(lines: list[GuardrailLine]) -> str:
    width = max((len(line.key) for line in lines), default=0)
    rendered = []
    for line in lines:
        rendered.append(f"{line.key:<{width}}  {line.value!r}  ({line.source})")
    return "\n".join(rendered)


def resolve_effective_config_lines(
    *,
    project_root: Path | str,
    agent_name: str | None = None,
) -> list[GuardrailLine]:
    """Per-key effective-config values with provenance: recursion limits + MCP tuning.

    Project-wide by default (``abt config resolve``); pass *agent_name* to also
    resolve the agent's top-level recursion limit (same precedence as an actual
    run). This is a different, denser view than :func:`resolve_guardrail_lines`
    (timeouts / model-call cap / token budget / loop detection), which always
    requires an agent.
    """
    root = Path(project_root).resolve()
    agent = agent_name.strip() if agent_name and agent_name.strip() else None
    node = _load_agent_node(agent, project_root=root) if agent is not None else None

    guardrail_context = GuardrailContext(agent_name=agent) if agent else None
    resolver = ConfigResolver(
        project_root=root,
        project_config=resolve_scoped_project_config(root, guardrail_context) or ProjectConfig.from_abt_yaml(root),
        guardrail_context=guardrail_context,
    )
    pc = resolver.scoped_project_config()

    lines: list[GuardrailLine] = []

    graph_limit = resolver.resolve_graph_recursion_limit(agent_name=agent)
    lines.append(
        GuardrailLine(
            key="recursion_limit.graph",
            value=graph_limit,
            source=(
                "abt.yaml config.recursion_limit" if pc is not None and pc.recursion_limit is not None else "default"
            ),
        )
    )

    if node is not None:
        top_limit = resolver.resolve_top_level_recursion_limit(node)
        lines.append(
            GuardrailLine(
                key="recursion_limit.top_level",
                value=top_limit,
                source=(
                    f"agent frontmatter ({agent})" if node.recursion_limit is not None else "recursion_limit.graph"
                ),
            )
        )

    sub_limit = resolver.resolve_subagent_recursion_limit(None, agent_name=agent)
    lines.append(
        GuardrailLine(
            key="recursion_limit.subagent_default",
            value=sub_limit,
            source=(
                "abt.yaml config.default_subagent_recursion_limit"
                if pc is not None and pc.default_subagent_recursion_limit is not None
                else "heuristic (derived from recursion_limit.graph)"
            ),
        )
    )

    mcp = resolver.resolve_mcp_settings()
    mcp_source = "abt.yaml" if pc is not None and (root / "abt.yaml").is_file() else "default"
    mcp_fields = (
        "mcp_tool_cache_ttl_seconds",
        "mcp_source_max_concurrency",
        "mcp_get_tools_timeout_seconds",
        "mcp_get_tools_retries",
        "mcp_get_tools_retry_base_ms",
        "min_offload_chars",
    )
    lines.extend(GuardrailLine(key=f"mcp.{f}", value=getattr(mcp, f), source=mcp_source) for f in mcp_fields)

    from abt.contracts.flags import get_invocation_flags

    sanitize_source = "invocation flags" if get_invocation_flags() is not None else "abt.yaml / default"
    lines.append(GuardrailLine(key="mcp.sanitize_schemas", value=mcp.sanitize_schemas, source=sanitize_source))

    return lines


@dataclass(frozen=True, slots=True)
class MiddlewareLine:
    position: int
    name: str
    config: str
    source: str


def _format_config_params(config: dict[str, Any]) -> str:
    """Format middleware config dict as compact key=value pairs."""
    if not config:
        return ""
    parts = []
    for k, v in config.items():
        if k == "enabled":
            continue
        parts.append(f"{k}={v}")
    return ", ".join(parts)


def _resolve_middleware_with_sources(
    node: AgentNode,
    project_config: ProjectConfig,
    entry_middleware: list[dict[str, Any]] | None,
) -> list[MiddlewareLine]:
    """Resolve middleware stack and annotate each entry with its source layer.

    Delegates to :func:`_resolve_middleware_declarations_with_sources` — the
    same merge orchestration used at runtime — instead of replaying the layer
    sequence here, so introspection can't drift from what actually dispatches.
    """
    from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations_with_sources

    stack, sources = _resolve_middleware_declarations_with_sources(
        node,
        project_config,
        entry_middleware_override=entry_middleware,
    )
    result: list[MiddlewareLine] = []
    for i, entry in enumerate(stack, start=1):
        name = next(iter(entry))
        result.append(
            MiddlewareLine(
                position=i,
                name=name,
                config=_format_config_params(entry[name] or {}),
                source=sources.get(name, "unknown"),
            )
        )
    return result


def resolve_middleware_lines(
    *,
    agent_name: str,
    project_root: Path | str,
) -> list[MiddlewareLine]:
    """Resolve the middleware stack for *agent_name* with source annotations."""
    root = Path(project_root).resolve()
    agent = agent_name.strip()
    node = _load_agent_node(agent, project_root=root)
    guardrail_context = GuardrailContext(agent_name=agent)
    project_config = resolve_scoped_project_config(root, guardrail_context) or ProjectConfig.from_abt_yaml(root)

    # This entry point always resolves *agent*'s own middleware stack in isolation — there is
    # no separate entry-agent override to layer in (that only matters for a delegate deeper
    # in an active dispatch's graph; see GuardrailContext.entry_middleware).
    entry_middleware: list[dict[str, Any]] | None = None

    return _resolve_middleware_with_sources(node, project_config, entry_middleware)


def format_middleware_lines(lines: list[MiddlewareLine], *, agent_name: str) -> str:
    """Format middleware lines as a table."""
    if not lines:
        return f"Resolved middleware stack for agent '{agent_name}': (empty)"

    # Compute column widths
    header_pos = "#"
    header_name = "Middleware"
    header_config = "Config"
    header_source = "Source"

    pos_w = max(len(header_pos), max(len(str(line.position)) for line in lines))
    name_w = max(len(header_name), max(len(line.name) for line in lines))
    config_w = max(len(header_config), max(len(line.config) for line in lines))
    source_w = max(len(header_source), max(len(line.source) for line in lines))

    title = f"Resolved middleware stack for agent '{agent_name}':"
    header = (
        f"  {header_pos:<{pos_w}}  {header_name:<{name_w}}  {header_config:<{config_w}}  {header_source:<{source_w}}"
    )
    rows = []
    for line in lines:
        rows.append(
            f"  {line.position:<{pos_w}}  {line.name:<{name_w}}  {line.config:<{config_w}}  {line.source:<{source_w}}"
        )
    return "\n".join([title, header, *rows])


__all__ = [
    "GuardrailLine",
    "MiddlewareLine",
    "format_guardrail_lines",
    "format_middleware_lines",
    "resolve_effective_config_lines",
    "resolve_guardrail_lines",
    "resolve_middleware_lines",
]
