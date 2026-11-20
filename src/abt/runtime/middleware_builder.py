"""Build the declared part of an agent's middleware stack from ``middleware_declarations``.

Registry lookup → config validation → constraint-ordering → factory dispatch. The final
ordered stack (declared middleware plus abt's builtins) is owned by
:func:`abt.runtime.agent_factory._assemble_middleware`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from abt.exceptions import ProfileError, RuntimeExecutionError
from abt.infra._middleware_bridge import resolve_bound_tool_name
from abt.log import get_logger
from abt.middleware.builtins import ToolCallLimitSettings
from abt.middleware.registry import (
    FactoryContext,
    get_middleware_factory,
    order_middleware,
    parse_middleware_config,
)
from abt.packages.workspace_routes import WorkspaceRoute
from abt.runtime.base import get_model, get_project_root
from abt.runtime.config import AgentConfig
from abt.runtime_context import get_profile

logger = get_logger(__name__)

__all__ = ["build_middleware_stack"]


def _profile_default_model_id() -> str | None:
    """The active profile's default model (what ``get_model(None)`` builds); ``None`` without a profile."""
    try:
        return get_profile().model_id
    except ProfileError:
        return None


def build_middleware_stack(
    config: AgentConfig,
    *,
    run_results_dir: Path,
    workspace_routes: list[WorkspaceRoute] | None = None,
    context_root: Path | None = None,
    agent_name: str | None = None,
    only: frozenset[str] | None = None,
    model_factory: Callable[..., Any] | None = None,
    subagent: bool = False,
) -> list[Any]:
    """Instantiate *config.middleware_declarations*, ordered by their ``must_precede``/``must_follow`` constraints.

    *agent_name* (default ``config.name``) names the agent the instances are for — the
    supervisor's auto-built general-purpose subagent gets its own. *only* restricts the build to
    those declaration names (fresh instances of a subset, e.g. compaction for that subagent).
    *model_factory* (default :func:`~abt.runtime.base.get_model`) is what factories call to resolve
    the model of a helper such as ``compaction``. *subagent* marks the instances as built for an agent that
    runs inside its parent's run (see :attr:`FactoryContext.subagent`).

    Declarations are already unique by name (``merge_middleware_layers`` folds repeats).
    Config is parsed with the same helper ``abt compile`` validates with, so a bad key or
    value can only reach here when the manifest was bypassed.
    """
    providers_dir = get_project_root() / "middlewares"
    tool_names = frozenset(t.name for t in (config.tools or []) if getattr(t, "name", None))
    factory_ctx = FactoryContext(
        agent_name=agent_name or config.name,
        model_id=config.model_id,
        default_model_id=_profile_default_model_id(),
        model_kwargs=config.model_kwargs or None,
        output_schema=config.output_schema,
        synthesis_model=config.synthesis_model,
        get_model=model_factory or get_model,
        run_results_dir=run_results_dir,
        workspace_routes=workspace_routes,
        context_root=context_root,
        skill_allowmap=config.skill_allowlist,
        tool_names=tool_names,
        limited_tool_names=_limited_tool_names(config, tool_names),
        gated_tool_names=_gated_tool_names(config, tool_names),
        subagent=subagent,
    )

    try:
        declarations = order_middleware(config.middleware_declarations, providers_dir=providers_dir)
    except ValueError as exc:
        raise RuntimeExecutionError(f"Agent {config.name!r}: {exc}", code="E_MIDDLEWARE_ORDERING") from exc

    middleware: list[Any] = []
    for entry in declarations:
        mw_name = next(iter(entry))
        if only is not None and mw_name not in only:
            continue
        factory = get_middleware_factory(mw_name, providers_dir=providers_dir)
        try:
            mw_config = parse_middleware_config(mw_name, entry[mw_name], factory)
        except ValueError as exc:
            raise RuntimeExecutionError(f"Agent {config.name!r}: {exc}", code="E_INVALID_MIDDLEWARE") from exc
        if isinstance(factory, type):
            middleware.append(factory(mw_config, factory_ctx))
        else:
            middleware.extend(factory(mw_config, factory_ctx))

    if config.tool_confirmations:
        middleware = _drop_retry_for_confirmations(config.name, middleware)
    return middleware


def _limited_tool_names(config: AgentConfig, tool_names: frozenset[str]) -> frozenset[str]:
    """Bound tools a declared ``tool_call_limit`` caps, resolved like the factory resolves its keys.

    Validates with the factory's own model, so every value it enforces (a Jinja-rendered ``"3"``
    included) counts here. An invalid declaration yields no names: the build loop rejects it.
    """
    declared = next((e["tool_call_limit"] for e in config.middleware_declarations if "tool_call_limit" in e), None)
    if not isinstance(declared, dict):
        return frozenset()
    try:
        # ``enabled`` is a cascade directive, not a tool name (``parse_middleware_config`` drops it too).
        limits = ToolCallLimitSettings.model_validate({k: v for k, v in declared.items() if k != "enabled"}).root
    except ValueError:
        return frozenset()
    resolved = (resolve_bound_tool_name(str(spec), tool_names) for spec in limits)
    return frozenset(name for name in resolved if name)


def _gated_tool_names(config: AgentConfig, tool_names: frozenset[str]) -> frozenset[str]:
    """Bound tools that need a human confirmation, resolved like ``tools:`` entries."""
    resolved = (resolve_bound_tool_name(spec, tool_names) for spec in config.tool_confirmations or ())
    return frozenset(name for name in resolved if name)


def _drop_retry_for_confirmations(agent_name: str, middleware: list[Any]) -> list[Any]:
    """Drop ``tool_retry`` from an agent with confirmation-gated tools, and say so.

    A retry re-executes an approved call that failed without asking the approver again — for
    the mutating tools approvals usually gate, that can apply the change twice.
    """
    from langchain.agents.middleware import ToolRetryMiddleware

    kept = [m for m in middleware if not isinstance(m, ToolRetryMiddleware)]
    if len(kept) != len(middleware):
        logger.warning(
            "Agent %r: `tool_retry` is disabled because this agent has confirmation-gated tools "
            "(`approvals:`) — retrying would re-execute an approved call without a new approval. "
            "Silence this with `- tool_retry: {enabled: false}` on the agent.",
            agent_name,
        )
    return kept
