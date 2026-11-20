"""Tool-runtime settings resolver — merges tool > project > env > framework defaults.

Twin of :mod:`abt.runtime.confirmation_settings`, but for the orthogonal
concern of "how long may the tool body itself run".  Splitting the
resolvers is the runtime analogue of splitting
:class:`~abt.contracts.confirmation.ConfirmationPolicy` and
:class:`~abt.infra.tool_runtime.ToolRuntimePolicy`: a single choke
point per concern, nothing reads across.  The cascade and coercers are
shared via :mod:`abt.runtime.effective_config`.

Unlike the confirmation resolver, a non-zero project default
(``config.tools.defaults.execution_timeout``) or env var
(``ABT_TOOL_EXECUTION_TIMEOUT``) applies to **every** tool the agent
uses, not just tools that opt in via frontmatter.  This is the safety-
net behaviour: once you flip a project-wide cap on, no tool on any
agent can hang silently past that budget.  Per-tool frontmatter still
wins for tools that need a different number.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from abt.infra.tool_runtime import ToolRuntimePolicy
from abt.log import get_logger
from abt.runtime.agent_spec import ToolRuntimeSpec
from abt.runtime.effective_config import (
    coerce_timeout_seconds,
    extract_defaults_mapping,
    first_set,
    rekey_to_bound_tool_names,
)

logger = get_logger(__name__)

__all__ = ["resolve_tool_runtimes"]


def resolve_tool_runtimes(
    *,
    agent_tool_names: Iterable[str],
    agent_tool_runtime_specs: dict[str, ToolRuntimeSpec],
    project_tools: dict[str, Any] | None,
    tool_execution_timeout: float | None,
) -> dict[str, ToolRuntimePolicy]:
    """Return ``{tool_name: ToolRuntimePolicy}`` for every tool that has
    any runtime cap at any layer.

    *agent_tool_names* are the names the agent's tools are **bound** under (what the model emits and what
    :class:`~abt.runtime.tool_runtime_middleware.ToolRuntimeCapMiddleware` looks up), so a frontmatter
    ``source__tool`` spec is re-keyed to the bare MCP tool name before the cascade runs.

    Resolution precedence per field::

        tool-level frontmatter > project defaults > env defaults > framework defaults

    The framework default is "no cap" (``None``) so if nothing at any
    layer sets a cap for a tool we omit it from the output entirely —
    the wrapper then knows not to wrap the call at all, which keeps the
    happy path free of unnecessary ``asyncio.wait_for`` bookkeeping.
    """
    env_execution_timeout = coerce_timeout_seconds(tool_execution_timeout, label="execution_timeout")
    proj = extract_defaults_mapping(project_tools, label="config.tools")
    proj_execution_timeout = coerce_timeout_seconds(proj.get("execution_timeout"), label="execution_timeout")

    # Project / env defaults apply to every tool on the agent, so we
    # iterate the full tool list rather than only the spec map.
    tool_names = list(agent_tool_names)
    specs = rekey_to_bound_tool_names(agent_tool_runtime_specs, tool_names)
    for spec_name in sorted(specs.keys() - set(tool_names)):
        logger.warning(
            "execution_timeout is set for tool %r but the agent has no tool bound under that name; it is ignored",
            spec_name,
        )
    result: dict[str, ToolRuntimePolicy] = {}
    for tool_name in tool_names:
        spec = specs.get(tool_name)
        execution_timeout = first_set(
            spec.execution_timeout if spec is not None else None,
            proj_execution_timeout,
            env_execution_timeout,
        )
        if execution_timeout is None:
            continue  # no cap at any layer → omit entirely

        result[tool_name] = ToolRuntimePolicy(execution_timeout=execution_timeout)

    return result
