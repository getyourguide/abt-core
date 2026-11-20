"""Merge project ``abt.yaml`` (:class:`~abt.project.ProjectConfig`) with env-based :class:`~abt.infra.config.settings.Settings`.

Every setting resolves in one order: **CLI > env (``Settings``) > compiled ``abt.yaml``
(``manifest.project_config``) > default** — the same order as ``FLAG_REGISTRY``.

**Entry point:** Instantiate :class:`ConfigResolver` with the project root and optional
:class:`GuardrailContext`, then call its ``resolve_*`` methods.

**Run guardrails** (wall-clock timeouts, model-call cap, token budget):
Guardrails are declared exclusively via ``middleware:`` in ``abt.yaml`` or agent frontmatter.
The ``run_timeout``, ``model_call_limit``, and ``token_budget`` middleware entries are the sole
configuration surface — there are no standalone config fields for these.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.infra._middleware_bridge import resolve_bound_tool_name
from abt.infra.config.settings import Settings, get_settings
from abt.log import get_logger
from abt.project import ProjectConfig

if TYPE_CHECKING:
    from abt.runtime.agent_node import AgentNode

# Grace seconds added to graceful_timeout to derive hard_timeout when not set explicitly.
_DEFAULT_HARD_GRACE_SECONDS = 60.0
DEFAULT_RECURSION_LIMIT = 150

_guardrail_context_var: ContextVar[GuardrailContext | None] = ContextVar("abt_guardrail_context", default=None)

logger = get_logger(__name__)

#: Valid ``mode:`` values for a subagent reference (frontmatter, ``ABT_SUBAGENTS_MODE``, ``config.subagents.defaults``).
SUBAGENT_MODES: tuple[str, ...] = ("sync", "async", "fork")


@dataclass(frozen=True, slots=True)
class GuardrailContext:
    """Dispatch/run context for scoped ``abt.yaml`` guardrail resolution.

    *entry_middleware* is the dispatch-time entry agent's own effective middleware,
    threaded down so its delegates inherit it as a default layer (between ``abt.yaml``
    and each delegate's own frontmatter) unless a delegate overrides an entry by name.

    *token_budget_scope* is the running workflow's ``token_budget_scope``: it fills the
    ``token_budget`` scope of its agent nodes unless the agent's own frontmatter sets one.

    *downstream_stage* marks a workflow node that only runs after another agent has: it starts without
    ``steering`` (see :func:`abt.middleware.resolver.later_stage_middleware`).
    """

    agent_name: str | None = None
    entry_middleware: list | None = None
    token_budget_scope: str | None = None
    downstream_stage: bool = False


def get_guardrail_context() -> GuardrailContext | None:
    return _guardrail_context_var.get()


@contextmanager
def guardrail_context_scope(ctx: GuardrailContext | None) -> Iterator[None]:
    token = _guardrail_context_var.set(ctx)
    try:
        yield
    finally:
        _guardrail_context_var.reset(token)


def _project_root_from_env() -> Path | None:
    raw = os.environ.get("ABT_PROJECT_ROOT")
    if not raw:
        return None
    return Path(raw).expanduser().absolute()


def active_project_config() -> ProjectConfig | None:
    """The compiled project config for the current invocation (never read from ``abt.yaml``).

    Order: the active manifest's ``project_config`` (set by
    :func:`~abt.runtime.registry.reload_registry_from_manifest`), then the config bound by
    :func:`~abt.runtime_context.set_runtime`. ``None`` outside any project scope.
    """
    from abt.runtime.project_runtime import get_active_manifest

    manifest = get_active_manifest()
    if manifest is not None:
        return manifest.project_config
    from abt.runtime_context import active_project_config_or_none

    return active_project_config_or_none()


def _coalesce_project_config(
    *,
    project_root: Path | str | None,
    project_config: ProjectConfig | None,
    guardrail_context: GuardrailContext | None = None,
    agent_name: str | None = None,
) -> ProjectConfig | None:
    ctx = guardrail_context if guardrail_context is not None else get_guardrail_context()
    resolved_agent = agent_name if agent_name is not None else (ctx.agent_name if ctx else None)
    if project_config is not None:
        return project_config.for_agent(resolved_agent)
    pc = active_project_config()
    return pc.for_agent(resolved_agent) if pc is not None else None


def first_set(*values: Any) -> Any:
    """First non-``None`` value — callers pass layers highest-precedence first."""
    for value in values:
        if value is not None:
            return value
    return None


def coerce_timeout_seconds(value: Any, *, label: str | None = None) -> float | None:
    """Return a positive finite timeout in seconds, or ``None`` if invalid.

    With *label*, invalid values are logged as warnings (user-facing config);
    without it, they are dropped silently (internal middleware plumbing).
    """
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        if label:
            logger.warning("Invalid %s value %r — could not parse as float; ignoring", label, value)
        return None
    if v <= 0 or not math.isfinite(v):
        if label:
            logger.warning("Invalid %s value %r — must be a positive finite number; ignoring", label, value)
        return None
    return v


def rekey_to_bound_tool_names[T](by_spec_name: dict[str, T], bound_names: Iterable[str]) -> dict[str, T]:
    """Re-key *by_spec_name* from frontmatter spec names to the names tools are bound under.

    Frontmatter keys MCP tools as ``"source__tool"``, but the bound tool keeps the name the server reports
    (``"tool"``, possibly spelled differently) — the name the model emits in ``tool_call["name"]`` and the only
    one middleware can match on. The match is :func:`~abt.infra._middleware_bridge.resolve_bound_tool_name`, the
    same one ``tools:`` selection uses. A key that matches no bound tool keeps its spec name, which leaves the
    miss visible to the caller.
    """
    bound = frozenset(bound_names)
    resolved: dict[str, T] = {}
    for spec_name, value in by_spec_name.items():
        bound_name = resolve_bound_tool_name(spec_name, bound) or spec_name
        if bound_name in resolved:
            logger.warning("Several tool specs resolve to the tool %r; only the last one applies", bound_name)
        resolved[bound_name] = value
    return resolved


def extract_defaults_mapping(section: dict[str, Any] | None, *, label: str) -> dict[str, Any]:
    """Extract the ``defaults`` sub-dict from a raw config mapping (``{}`` when absent/invalid)."""
    if not section:
        return {}
    defaults = section.get("defaults")
    if defaults is None:
        return {}
    if not isinstance(defaults, dict):
        logger.warning(
            "%s.defaults is not a mapping (got %s) — ignoring these project defaults",
            label,
            type(defaults).__name__,
        )
        return {}
    return defaults


def _extract_mw_value(middleware_list: list[dict[str, Any]] | None, mw_name: str, key: str) -> Any | None:
    """Pull a scalar value from the first matching middleware entry in a list."""
    for entry in middleware_list or []:
        cfg = entry.get(mw_name)
        if cfg and isinstance(cfg, dict):
            val = cfg.get(key)
            if val is not None:
                return val
    return None


@dataclass(frozen=True, slots=True)
class EffectiveMcpSettings:
    """MCP fetch tuning + filesystem offload threshold (single source per invocation)."""

    mcp_tool_cache_ttl_seconds: float
    mcp_source_max_concurrency: int
    mcp_get_tools_timeout_seconds: float
    mcp_get_tools_retries: int
    mcp_get_tools_retry_base_ms: int
    min_offload_chars: int
    sanitize_schemas: bool = True


class ConfigResolver:
    """Single entry point for resolving runtime recursion and MCP settings.

    Instantiate once per CLI invocation with the project root and optional
    :class:`GuardrailContext`, then call ``resolve_*`` methods.  The project config
    is loaded once and reused across all method calls.

    Guardrail settings (timeouts, token budgets, model-call caps) are resolved
    directly from ``middleware_declarations`` via :func:`_extract_mw_value` —
    there are no resolver methods for them here.
    """

    def __init__(
        self,
        project_root: Path | str | None = None,
        project_config: ProjectConfig | None = None,
        guardrail_context: GuardrailContext | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._root = Path(project_root).resolve() if project_root is not None else _project_root_from_env()
        self._ctx = guardrail_context if guardrail_context is not None else get_guardrail_context()
        self._base_pc = project_config
        self._pc = _coalesce_project_config(
            project_root=self._root,
            project_config=project_config,
            guardrail_context=self._ctx,
        )
        self._settings = settings if settings is not None else get_settings()

    # ------------------------------------------------------------------
    # Recursion limits
    # ------------------------------------------------------------------

    def resolve_graph_recursion_limit(self, agent_name: str | None = None) -> int:
        """Effective recursion limit for the main LangGraph graph.

        Precedence: ``abt.yaml`` ``config.recursion_limit`` (``agents.<name>.config`` wins) → ``150``.
        """
        ctx_agent = self._ctx.agent_name if self._ctx else None
        if agent_name is not None and agent_name != ctx_agent:
            pc = _coalesce_project_config(
                project_root=self._root,
                project_config=self._base_pc,
                guardrail_context=self._ctx,
                agent_name=agent_name,
            )
        else:
            pc = self._pc
        value = first_set(pc.recursion_limit if pc is not None else None, DEFAULT_RECURSION_LIMIT)
        return max(1, int(value))

    def resolve_top_level_recursion_limit(self, node: AgentNode) -> int:
        """Limit for the root runnable of an agent (supervisor or vanilla).

        Precedence: agent frontmatter ``recursion_limit`` → :meth:`resolve_graph_recursion_limit`.
        """
        if node.recursion_limit is not None:
            value = max(1, int(node.recursion_limit))
            logger.debug("[CONFIG] Top-level recursion_limit for %r resolved from agent config: %d", node.name, value)
            return value
        value = self.resolve_graph_recursion_limit(agent_name=node.name)
        logger.debug("[CONFIG] Top-level recursion_limit for %r resolved from project config: %d", node.name, value)
        return value

    def resolve_subagent_recursion_limit(
        self,
        explicit_limit: int | None,
        agent_name: str | None = None,
    ) -> int:
        """Limit for a delegated subagent.

        Precedence: explicit override → ``config.default_subagent_recursion_limit`` →
        heuristic from effective graph limit (``max(25, min(parent - 10, 120))``).
        """
        if explicit_limit is not None:
            value = max(1, int(explicit_limit))
            logger.debug("[CONFIG] Subagent recursion_limit resolved from explicit override: %d", value)
            return value

        ctx_agent = self._ctx.agent_name if self._ctx else None
        if agent_name is not None and agent_name != ctx_agent:
            pc = _coalesce_project_config(
                project_root=self._root,
                project_config=self._base_pc,
                guardrail_context=self._ctx,
                agent_name=agent_name,
            )
        else:
            pc = self._pc
        if pc is not None and pc.default_subagent_recursion_limit is not None:
            value = max(1, int(pc.default_subagent_recursion_limit))
            logger.debug("[CONFIG] Subagent recursion_limit resolved from project config: %d", value)
            return value

        parent = self.resolve_graph_recursion_limit(agent_name=agent_name)
        value = max(25, min(parent - 10, 120))
        logger.debug("[CONFIG] Subagent recursion_limit resolved by heuristic from parent=%d: %d", parent, value)
        return value

    def resolve_subagent_mode(self, explicit_mode: str | None, agent_name: str | None = None) -> str:
        """Dispatch mode for a subagent: ``sync`` (blocking), ``async`` (background) or ``fork``.

        ``fork`` blocks like ``sync`` but starts the subagent from the parent's conversation
        (deepagents' experimental fork mode) instead of only the delegated task text.

        Precedence: per-subagent frontmatter ``mode:`` → ``ABT_SUBAGENTS_MODE`` (env) →
        ``config.subagents.defaults.mode`` (abt.yaml) → ``"sync"``. Reserve ``async`` for
        subagents expensive enough that blocking the parent turn on them is wasteful.
        """
        ctx_agent = self._ctx.agent_name if self._ctx else None
        if agent_name is not None and agent_name != ctx_agent:
            pc = _coalesce_project_config(
                project_root=self._root,
                project_config=self._base_pc,
                guardrail_context=self._ctx,
                agent_name=agent_name,
            )
        else:
            pc = self._pc
        proj_defaults = extract_defaults_mapping(pc.subagents if pc is not None else None, label="config.subagents")
        proj_mode = proj_defaults.get("mode")
        mode = first_set(explicit_mode, self._settings.subagents_mode, proj_mode, "sync")
        mode = str(mode).strip().lower()
        if mode not in SUBAGENT_MODES:
            logger.warning("Invalid subagent mode %r for agent %r — falling back to 'sync'", mode, agent_name)
            return "sync"
        return mode

    def resolve_subagent_timeout_seconds(self, agent_name: str | None = None) -> float | None:
        """Hard wall-clock timeout for a background subagent's run, in seconds.

        A background subagent is an ``asyncio.Task`` with no server-side owner to kill
        it — without a hard cap it can run for the lifetime of the process. ``None``
        disables the timeout (not recommended).

        Precedence: ``ABT_SUBAGENTS_TIMEOUT_SECONDS`` (env) →
        ``config.subagents.defaults.timeout_seconds`` (abt.yaml) → ``900.0`` (15 minutes).
        """
        ctx_agent = self._ctx.agent_name if self._ctx else None
        if agent_name is not None and agent_name != ctx_agent:
            pc = _coalesce_project_config(
                project_root=self._root,
                project_config=self._base_pc,
                guardrail_context=self._ctx,
                agent_name=agent_name,
            )
        else:
            pc = self._pc
        proj_defaults = extract_defaults_mapping(pc.subagents if pc is not None else None, label="config.subagents")
        proj_timeout = proj_defaults.get("timeout_seconds")
        timeout = first_set(self._settings.subagents_timeout_seconds, proj_timeout, 900.0)
        try:
            value = float(timeout)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid subagent timeout_seconds %r for agent %r — falling back to 900.0", timeout, agent_name
            )
            return 900.0
        if value <= 0:
            logger.warning(
                "Invalid subagent timeout_seconds %r for agent %r — falling back to 900.0", timeout, agent_name
            )
            return 900.0
        return value

    def resolve_workflow_tags_inherit(self) -> bool:
        """Whether a workflow's own ``tags:`` merge into every node's own tags for that run.

        Precedence: ``ABT_WORKFLOW_TAGS_INHERIT`` (env) →
        ``config.workflows.defaults.tags_inherit`` (abt.yaml) → ``True``. Not agent-scoped — one project-wide
        switch, unlike :meth:`resolve_subagent_mode`.
        """
        proj_defaults = extract_defaults_mapping(
            self._pc.workflows if self._pc is not None else None, label="config.workflows"
        )
        from abt.infra._middleware_bridge import coerce_bool

        value = first_set(self._settings.workflow_tags_inherit, proj_defaults.get("tags_inherit"), True)
        return coerce_bool(value)

    # ------------------------------------------------------------------
    # MCP settings
    # ------------------------------------------------------------------

    def resolve_mcp_settings(self) -> EffectiveMcpSettings:
        """Effective MCP/offload settings for this project root."""
        from abt.contracts.flags import get_invocation_flags

        flags = get_invocation_flags()
        if flags is not None:
            sanitize = flags.sanitize_mcp_schemas
        elif self._root is not None:
            from abt.project import yaml_flag_bool

            sanitize = yaml_flag_bool(self._root, "sanitize_mcp_schemas", default=True)
        else:
            sanitize = True

        from abt.infra.config.settings import MCP_TUNING_DEFAULTS

        pc = self._pc
        return EffectiveMcpSettings(
            **{
                key: first_set(getattr(pc, key) if pc is not None else None, MCP_TUNING_DEFAULTS[key])
                for key in MCP_TUNING_DEFAULTS
            },
            sanitize_schemas=sanitize,
        )

    # ------------------------------------------------------------------
    # Agent / project config accessors
    # ------------------------------------------------------------------

    def project_config_for_agent(self, agent_name: str) -> ProjectConfig:
        """Scoped :class:`~abt.project.ProjectConfig` for *agent_name*."""
        pc = _coalesce_project_config(project_root=self._root, project_config=self._base_pc, agent_name=agent_name)
        return pc if pc is not None else ProjectConfig()

    def scoped_project_config(self) -> ProjectConfig | None:
        """Return the loaded scoped :class:`~abt.project.ProjectConfig` (may be ``None``)."""
        return self._pc


# ---------------------------------------------------------------------------
# Module-level convenience shims
# ---------------------------------------------------------------------------


def resolve_effective_mcp_settings(
    *,
    project_root: Path | str | None = None,
    settings: Settings | None = None,
) -> EffectiveMcpSettings:
    return ConfigResolver(project_root=project_root, settings=settings).resolve_mcp_settings()


def resolve_top_level_agent_recursion_limit(
    *,
    node: AgentNode,
    project_root: Path | str | None = None,
    project_config: ProjectConfig | None = None,
    guardrail_context: GuardrailContext | None = None,
) -> int:
    return ConfigResolver(
        project_root=project_root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    ).resolve_top_level_recursion_limit(node)


def resolve_subagent_recursion_limit(
    *,
    explicit_limit: int | None,
    project_root: Path | str | None = None,
    project_config: ProjectConfig | None = None,
    guardrail_context: GuardrailContext | None = None,
    agent_name: str | None = None,
) -> int:
    return ConfigResolver(
        project_root=project_root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    ).resolve_subagent_recursion_limit(explicit_limit, agent_name=agent_name)


def resolve_subagent_mode(
    *,
    explicit_mode: str | None,
    project_root: Path | str | None = None,
    project_config: ProjectConfig | None = None,
    guardrail_context: GuardrailContext | None = None,
    agent_name: str | None = None,
) -> str:
    return ConfigResolver(
        project_root=project_root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    ).resolve_subagent_mode(explicit_mode, agent_name=agent_name)


def resolve_subagent_timeout_seconds(
    *,
    project_root: Path | str | None = None,
    project_config: ProjectConfig | None = None,
    guardrail_context: GuardrailContext | None = None,
    agent_name: str | None = None,
) -> float | None:
    return ConfigResolver(
        project_root=project_root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    ).resolve_subagent_timeout_seconds(agent_name=agent_name)


def resolve_workflow_tags_inherit(
    *,
    project_root: Path | str | None = None,
    project_config: ProjectConfig | None = None,
    guardrail_context: GuardrailContext | None = None,
) -> bool:
    return ConfigResolver(
        project_root=project_root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    ).resolve_workflow_tags_inherit()


def resolve_scoped_project_config(
    project_root: Path | str,
    guardrail_context: GuardrailContext | None = None,
    *,
    project_config: ProjectConfig | None = None,
) -> ProjectConfig | None:
    return _coalesce_project_config(
        project_root=project_root,
        project_config=project_config,
        guardrail_context=guardrail_context,
    )


def resolve_project_config_for_agent(
    project_root: Path | str,
    agent_name: str,
    *,
    guardrail_context: GuardrailContext | None = None,
) -> ProjectConfig:
    return ConfigResolver(
        project_root=project_root,
        guardrail_context=guardrail_context,
    ).project_config_for_agent(agent_name)
