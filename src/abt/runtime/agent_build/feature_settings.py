"""Resolve per-agent feature fields (confirmations, runtimes, contracts, tools)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.infra.config.settings import get_settings
from abt.infra.llm.tool_result_cache import ToolResultCache
from abt.runtime.agent_build.types import AgentRole
from abt.runtime.agent_node import AgentNode
from abt.runtime.agent_spec import AgentSpecCore
from abt.runtime.base import get_contracts_dir, get_project_root
from abt.runtime.confirmation_settings import resolve_tool_confirmations
from abt.runtime.contract_resolver import resolve_contract
from abt.runtime.tool_runtime_settings import resolve_tool_runtimes


def resolve_expose_fs_tools(node: AgentSpecCore, role: AgentRole) -> bool:
    """Resolve ``expose_fs_tools``; ``None`` in frontmatter -> role default at factory time."""
    if node.expose_fs_tools is not None:
        return node.expose_fs_tools
    return role == "supervisor"


def supervisor_has_file_tools(node: AgentSpecCore, *, has_subagents: bool) -> bool:
    """Whether the supervisor runtime prompt may embed ``/workspace/context/...`` paths."""
    return has_subagents and resolve_expose_fs_tools(node, "supervisor")


def resolve_strict_tools(
    project_strict_tools: bool,
    *,
    project_root: Path | str | None = None,
) -> bool:
    """Invocation flags, then project flags, then default ``False``. Project-wide; no per-agent override."""
    from abt.contracts.flags import get_invocation_flags
    from abt.project import yaml_flag_bool

    flags = get_invocation_flags()
    if flags is not None:
        return flags.strict_tools
    if project_root is not None:
        return yaml_flag_bool(
            project_root,
            "strict_tools",
            default=project_strict_tools,
        )
    return project_strict_tools


def resolve_offload_binary_content(*, project_root: Path | str | None = None) -> bool:
    """Invocation flags, then project flags, then default ``False``. Project-wide; no per-agent override."""
    from abt.contracts.flags import get_invocation_flags
    from abt.project import yaml_flag_bool

    flags = get_invocation_flags()
    if flags is not None:
        return flags.offload_binary_content
    if project_root is not None:
        return yaml_flag_bool(project_root, "offload_binary_content", default=False)
    return False


def resolve_general_purpose_enabled(node: AgentNode, project_default: bool | None) -> bool | None:
    """Resolve whether the general-purpose subagent is auto-injected for this agent."""
    if node.general_purpose_subagent is not None:
        return node.general_purpose_subagent
    return project_default


def resolve_agent_confirmations(node: AgentNode, project_confirmation: dict[str, Any] | None) -> Any:
    """Resolve per-tool confirmation policies from frontmatter, project defaults, and env."""
    s = get_settings()
    return resolve_tool_confirmations(
        agent_tool_confirmations=node.tool_confirmations,
        project_confirmation=project_confirmation,
        confirmation_enabled=s.confirmation_enabled,
        confirmation_approval_timeout=s.confirmation_approval_timeout,
        confirmation_on_approval_timeout=s.confirmation_on_approval_timeout,
        confirmation_on_missing_gate=s.confirmation_on_missing_gate,
    )


def resolve_agent_runtimes(node: AgentNode, tools: list[Any], project_tools: dict[str, Any] | None) -> Any:
    """Resolve per-tool runtime policies from frontmatter, project defaults, and env, keyed by bound tool name."""
    s = get_settings()
    return resolve_tool_runtimes(
        agent_tool_names=[name for t in tools if (name := getattr(t, "name", None))],
        agent_tool_runtime_specs=node.tool_runtime_specs,
        project_tools=project_tools,
        tool_execution_timeout=s.tool_execution_timeout,
    )


def select_system_prompt(
    node: AgentNode,
    *,
    has_file_tools: bool,
    runtime_no_file_tools_prompt: str | None = None,
) -> str:
    """Pick the compiled prompt variant for *node* (no rendering happens here)."""
    if node.source_path.suffix == ".py":
        return node.system_prompt
    if not has_file_tools and runtime_no_file_tools_prompt:
        return runtime_no_file_tools_prompt
    return node.system_prompt


def resolve_node_contract(node: AgentNode) -> Any:
    """Resolve ``node.output_schema`` to a Pydantic model class, or ``None``.

    Accepts either a dotted path (``'summary.SummaryResponse'``) pointing to a
    Pydantic model under ``contracts/``, or an inline JSON Schema dict.

    Both forms get the arg-shape repair here: this is the one place an ``output_schema`` becomes
    a model class, so it is the only place to attach it exactly once.
    """
    from abt.infra.llm.structured_output_arg_repair import with_arg_shape_repair

    raw = node.output_schema
    if not raw:
        return None
    if isinstance(raw, dict):
        from abt.runtime.contract_resolver import inline_schema_to_model

        inline_name = node.name.replace("-", "_").title().replace("_", "") or "InlineSchema"
        return with_arg_shape_repair(inline_schema_to_model(raw, name=inline_name))
    return with_arg_shape_repair(resolve_contract(raw, get_contracts_dir(), project_root=get_project_root()))


def resolve_agent_tool_result_cache(
    project_tool_result_cache: dict[str, Any] | None,
) -> ToolResultCache | None:
    """Resolve per-run tool result cache settings.

    ``config.tool_result_cache.cacheable_tools`` fully *replaces*
    :data:`~abt.infra.llm.tool_result_cache.DEFAULT_CACHEABLE_TOOLS` when set (not merged) —
    one explicit list, not two mechanisms to reason about. Omit it to keep the generic
    file/search-tool defaults.
    """
    from abt.infra._middleware_bridge import coerce_bool

    env_enabled = get_settings().tool_result_cache_enabled

    if env_enabled is False:
        return None

    yaml_enabled: bool | None = None
    if project_tool_result_cache is not None and "enabled" in project_tool_result_cache:
        yaml_enabled = coerce_bool(project_tool_result_cache["enabled"])

    if yaml_enabled is not None:
        enabled = yaml_enabled
    elif env_enabled is True:
        enabled = True
    else:
        enabled = False

    if not enabled:
        return None

    max_entries = (project_tool_result_cache or {}).get("max_entries", 256)

    cacheable_tools_raw = (project_tool_result_cache or {}).get("cacheable_tools")
    if isinstance(cacheable_tools_raw, list) and cacheable_tools_raw:
        cacheable_tools = frozenset(str(name) for name in cacheable_tools_raw)
        return ToolResultCache(cacheable_tools=cacheable_tools, max_entries=max_entries)

    return ToolResultCache(max_entries=max_entries)
