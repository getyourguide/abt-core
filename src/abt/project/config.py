"""``ProjectConfig``: the typed, validated ``abt.yaml`` ``config:`` section.

Also owns the config-key hygiene helpers (unknown key warnings) and the
``agents:.*.config`` scoped-guardrail-overlay merge (:meth:`ProjectConfig.for_agent`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PositiveInt, ValidationError, field_validator

from abt.checkpoint.spec import CheckpointConfig
from abt.exceptions import DOCS_BASE_URL, ProjectConfigError
from abt.infra.config.rule_ids import normalize_rule_ids
from abt.infra.config.settings import MCP_TUNING_DEFAULTS
from abt.log import get_logger
from abt.project.yaml_io import _load_abt_yaml, _merge_dict, project_var_callable

logger = get_logger(__name__)


def _expand_middleware_shorthand(value: Any) -> Any:
    """``- name`` means ``- name: {}`` here as in agent frontmatter (see ``parse_middleware_list``)."""
    if isinstance(value, list):
        return [{item: {}} if isinstance(item, str) else item for item in value]
    return value


_MiddlewareEntries = Annotated[list[dict[str, Any]] | None, BeforeValidator(_expand_middleware_shorthand)]


class _StrictBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _ConfluenceBlock(_StrictBlock):
    space: str = ""


class _TestingBlock(_StrictBlock):
    judge_model_id: str | None = None
    judge_temperature: float | None = None


class _DoctorBlock(_StrictBlock):
    deep_max_concurrency: PositiveInt = 4
    disable: list[str] = Field(default_factory=list)

    _normalize_ids = field_validator("disable", mode="before")(normalize_rule_ids)


class WatchRetentionConfig(_StrictBlock):
    """``config.watch.retention``: how ``abt watch consume`` prunes ``target/run_results/`` (see its flags)."""

    prune: bool = True
    keep_runs: int = Field(20, ge=0)
    keep_failed_runs: int = Field(10, ge=0)
    max_age_hours: float = Field(24.0, ge=0)
    max_total_mb: float = Field(512.0, ge=0)
    reclaim_repos_cache: bool = True
    sweep_interval_seconds: float = Field(60.0, gt=0)


class _WatchBlock(_StrictBlock):
    retention: WatchRetentionConfig = Field(default_factory=WatchRetentionConfig)


class AgentScopedConfig(_StrictBlock):
    """``agents.<name>.config`` in ``abt.yaml`` — guardrail overlay applied on top of ``config:``."""

    recursion_limit: PositiveInt | None = None
    default_subagent_recursion_limit: PositiveInt | None = None
    middleware: _MiddlewareEntries = None
    synthesis_model: dict[str, Any] | None = None


class _AgentEntryBlock(_StrictBlock):
    config: AgentScopedConfig = Field(default_factory=AgentScopedConfig)


class _ConfigBlock(_StrictBlock):
    """Raw ``config:`` mapping of ``abt.yaml`` — validated strictly (unknown keys are errors)."""

    confluence: _ConfluenceBlock = Field(default_factory=_ConfluenceBlock)
    testing: _TestingBlock = Field(default_factory=_TestingBlock)
    doctor: _DoctorBlock = Field(default_factory=_DoctorBlock)
    watch: _WatchBlock = Field(default_factory=_WatchBlock)
    package_root: str | None = None
    min_offload_chars: int = MCP_TUNING_DEFAULTS["min_offload_chars"]
    mcp_tool_cache_ttl_seconds: float = MCP_TUNING_DEFAULTS["mcp_tool_cache_ttl_seconds"]
    mcp_source_max_concurrency: int = MCP_TUNING_DEFAULTS["mcp_source_max_concurrency"]
    mcp_get_tools_timeout_seconds: float = MCP_TUNING_DEFAULTS["mcp_get_tools_timeout_seconds"]
    mcp_get_tools_retries: int = MCP_TUNING_DEFAULTS["mcp_get_tools_retries"]
    mcp_get_tools_retry_base_ms: int = MCP_TUNING_DEFAULTS["mcp_get_tools_retry_base_ms"]
    routing_timeout_seconds: float = 120.0
    source_fetch_timeout_seconds: float = 60.0
    context_mode: str | None = None
    recursion_limit: PositiveInt | None = None
    default_subagent_recursion_limit: PositiveInt | None = None
    synthesis_model: dict[str, Any] | None = None
    middleware: _MiddlewareEntries = None
    footnote: dict[str, Any] | None = None
    model_kwargs: dict[str, Any] | None = None
    tool_result_cache: dict[str, Any] | None = None
    general_purpose_subagent: bool | None = None
    handlers: dict[str, Any] | None = None
    confirmation: dict[str, Any] | None = None
    tools: dict[str, Any] | None = None
    subagents: dict[str, Any] | None = None
    workflows: dict[str, Any] | None = None
    checkpoint: CheckpointConfig | None = None
    #: Read by :mod:`abt.packages.config`.
    packages: dict[str, Any] | None = None


def _raw_sections(raw_abt: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """``(config, agents, approvals)`` top-level blocks of ``abt.yaml``, shape-checked."""
    sections: dict[str, Any] = {}
    for key in ("config", "agents", "approvals"):
        value = raw_abt.get(key)
        if value is not None and not isinstance(value, dict):
            raise ProjectConfigError(
                f"abt.yaml {key}: must be a mapping, got {type(value).__name__}.",
                code="E_INVALID_PROJECT_CONFIG",
            )
        sections[key] = value
    return sections["config"] or {}, sections["agents"] or {}, sections["approvals"]


_HANDLER_USE_SITE_BLOCKS = frozenset({"run_lifecycle", "agent_defaults"})


def _render_sections(
    raw_cfg: dict[str, Any], raw_agents: dict[str, Any], var_callable: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Render ``var()``/``env_var()`` in ``config:`` and ``agents:`` (strict: a missing var is an error).

    Middleware values are coerced back to numbers/bools (an untyped block nothing else coerces)
    and keep their ``env_var()`` calls verbatim (secrets) for the agent-build render. That render evaluates
    every template-looking string of the merged stack, so a ``var()`` value holding ``{`` is written inert.
    """
    from abt.context.io_config_template import TemplateUndefinedError, render_config_tree

    def _render(key: str, value: Any) -> Any:
        mw = key == "middleware"
        if key == "handlers" and isinstance(value, dict):
            # The event lists carry handler kwargs; the use-site resolver renders those once. A second render
            # here would resolve env_var() into the manifest and re-expand text a var() value produced.
            return {
                k: v if k in _HANDLER_USE_SITE_BLOCKS else render_config_tree(v, var_callable=var_callable)
                for k, v in value.items()
            }
        return render_config_tree(
            value, var_callable=var_callable, coerce_scalars=mw, defer_env_var=mw, inert_var_output=mw
        )

    try:
        cfg = {k: _render(k, v) for k, v in raw_cfg.items()}
        agents: dict[str, Any] = {}
        for name, entry in raw_agents.items():
            scoped = entry.get("config") if isinstance(entry, dict) else None
            if isinstance(scoped, dict):
                entry = {**entry, "config": {k: _render(k, v) for k, v in scoped.items()}}
            agents[name] = entry
    except TemplateUndefinedError as exc:
        raise ProjectConfigError(f"abt.yaml: {exc}", code="E_INVALID_PROJECT_CONFIG") from exc
    return cfg, agents


def _validation_error(exc: ValidationError, *, prefix: str) -> ProjectConfigError:
    import difflib

    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err["loc"])
        msg = err["msg"]
        if err["type"] == "extra_forbidden":
            known = set(_ConfigBlock.model_fields) if prefix == "config" else set(AgentScopedConfig.model_fields)
            close = difflib.get_close_matches(str(err["loc"][-1]), known, n=1)
            msg = "unknown key" + (f" (did you mean {close[0]!r}?)" if close else "")
        parts.append(f"{prefix}.{loc}: {msg}" if loc else f"{prefix}: {msg}")
    return ProjectConfigError(
        "Invalid abt.yaml: " + " | ".join(parts),
        code="E_INVALID_PROJECT_CONFIG",
        hint=f"See {DOCS_BASE_URL}reference/configuration/.",
    )


class ProjectConfig(BaseModel):
    """Non-secret project-level settings from ``abt.yaml`` ``config:`` section.

    Built once at compile (:meth:`from_abt_yaml`, ``var()``-rendered with the compile's vars)
    and stored on the manifest as ``project_config``. Runtime reads it from there.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    confluence_space: str = ""
    # MCP fetch tuning + offload threshold — defaults owned by MCP_TUNING_DEFAULTS.
    min_offload_chars: int = MCP_TUNING_DEFAULTS["min_offload_chars"]
    mcp_tool_cache_ttl_seconds: float = MCP_TUNING_DEFAULTS["mcp_tool_cache_ttl_seconds"]
    mcp_source_max_concurrency: int = MCP_TUNING_DEFAULTS["mcp_source_max_concurrency"]
    mcp_get_tools_timeout_seconds: float = MCP_TUNING_DEFAULTS["mcp_get_tools_timeout_seconds"]
    mcp_get_tools_retries: int = MCP_TUNING_DEFAULTS["mcp_get_tools_retries"]
    mcp_get_tools_retry_base_ms: int = MCP_TUNING_DEFAULTS["mcp_get_tools_retry_base_ms"]
    routing_timeout_seconds: float = 120.0
    source_fetch_timeout_seconds: float = 60.0
    package_root: str | None = None
    judge_model_id: str | None = None
    judge_temperature: float | None = None
    doctor_deep_max_concurrency: int = 4
    #: ``config.doctor.disable``: rule ids ``abt doctor`` drops for every agent and for project-level findings.
    doctor_disable: list[str] = Field(default_factory=list)
    #: ``config.watch.retention``; ``abt watch consume`` reads it from ``abt.yaml`` without a compile.
    watch_retention: WatchRetentionConfig = Field(default_factory=WatchRetentionConfig)
    context_mode: Literal["auto", "lazy", "full"] | None = None
    recursion_limit: int | None = None
    default_subagent_recursion_limit: int | None = None
    #: Optional ``config.synthesis_model`` mapping from ``abt.yaml``.
    synthesis_model: dict[str, Any] | None = None
    #: Declarative middleware stack from ``config.middleware`` in ``abt.yaml``.
    middleware: list[dict[str, Any]] | None = None
    #: Optional ``config.footnote`` mapping from ``abt.yaml`` controlling footer display.
    footnote: dict[str, Any] | None = None
    #: Optional ``config.model_kwargs`` from ``abt.yaml``.  Merged (profile < project < agent)
    #: and forwarded to the LangChain chat model constructor.  Provider-specific keys
    #: (e.g. ``top_p``, ``top_k``) that don't collide with first-class fields.
    model_kwargs: dict[str, Any] | None = None
    #: Optional ``config.tool_result_cache`` mapping from ``abt.yaml``.
    tool_result_cache: dict[str, Any] | None = None
    #: Whether to auto-inject the Deep Agents general-purpose subagent project-wide.
    #: ``None`` (default) defers to deepagents' default behaviour (currently enabled);
    #: ``false`` disables it for all delegation agents.
    general_purpose_subagent: bool | None = None
    #: Raw ``config.handlers`` mapping from ``abt.yaml`` — resolved against the handler
    #: registry during compile to build :class:`~abt.core.handlers.models.ProjectHandlersConfig`.
    handlers: dict[str, Any] | None = None
    #: Optional ``config.confirmation`` mapping from ``abt.yaml``.
    #: Sets default policy values applied to every per-tool confirmation in the project.
    #: Per-tool fields in agent frontmatter always win over these.
    #:
    #:   config:
    #:     confirmation:
    #:       defaults:
    #:         approval_timeout: 180
    #:         on_approval_timeout: deny
    #:         on_missing_gate: raise
    confirmation: dict[str, Any] | None = None
    #: Optional ``config.tools`` mapping from ``abt.yaml``.  Separate from
    #: ``config.confirmation`` on purpose: runtime caps apply whether or
    #: not a tool needs human approval, so they do not belong under the
    #: confirmation umbrella.  ``defaults.execution_timeout`` acts as a
    #: project-wide safety net — applied to every tool on every agent
    #: unless overridden by per-tool agent frontmatter.
    #:
    #:   config:
    #:     tools:
    #:       defaults:
    #:         execution_timeout: 300   # seconds; caps any hanging tool
    tools: dict[str, Any] | None = None
    #: Optional ``config.subagents`` mapping from ``abt.yaml``.
    #: ``defaults.mode`` sets the project-wide dispatch mode for subagents
    #: that don't declare their own ``mode:`` in frontmatter — reserve
    #: ``async`` for subagents expensive enough that blocking the parent
    #: turn on them is wasteful. ``defaults.timeout_seconds`` caps how long
    #: a background subagent may run before it's force-stopped (status
    #: ``timeout``). Background subagents always push a completion notice
    #: to the parent's next turn — this is not configurable.
    #:
    #:   config:
    #:     subagents:
    #:       defaults:
    #:         mode: sync             # sync | async
    #:         timeout_seconds: 900   # hard cap for background subagent runs
    subagents: dict[str, Any] | None = None
    #: Optional ``config.workflows`` mapping from ``abt.yaml``.
    #: ``defaults.tags_inherit`` controls whether a workflow's own ``tags:`` (workflows/*.yaml)
    #: merge into every node's per-agent tags for that run (``true``, the default) or apply
    #: only to the Braintrust workflow root span instead (``false`` — see
    #: ``abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope``).
    #:
    #:   config:
    #:     workflows:
    #:       defaults:
    #:         tags_inherit: false   # default true
    workflows: dict[str, Any] | None = None
    #: Optional ``config.checkpoint`` mapping from ``abt.yaml``.
    #: Sets project-wide checkpoint defaults (backend, config, thread_id).
    #:
    #:   config:
    #:     checkpoint:
    #:       backend: sqlite
    #:       # path defaults to target/checkpoint/checkpoints.sqlite
    checkpoint: CheckpointConfig | None = None
    #: Raw ``config.packages`` mapping (per-package settings, see :mod:`abt.packages.config`).
    packages: dict[str, Any] | None = None
    #: ``agents.<name>.config`` guardrail overlays from ``abt.yaml`` — applied by :meth:`for_agent`.
    agent_overrides: dict[str, AgentScopedConfig] = Field(default_factory=dict)
    #: Optional top-level ``approvals:`` section from ``abt.yaml`` (independent of ``config:``).
    #: Controls enabled/disabled, default resource, on_unresolved policy, bypass, and resources dict.
    #:
    #:   approvals:
    #:     enabled: true
    #:     default: slack_oncall          # optional project-wide default resource
    #:     on_missing: raise              # raise | warn | disable
    #:     bypass: null                   # null | approve | deny (project-wide bypass)
    #:     resources:
    #:       slack_oncall:
    #:         type: slack
    #:         config: { channel_id: C0MOCK00003, bot_token: "{{ env_var('SLACK_BOT_TOKEN') }}" }
    #:         allowed_approvers: { users: [U042ALICE], groups: [mock-oncall] }
    approvals: dict[str, Any] | None = None

    @field_validator("context_mode", mode="before")
    @classmethod
    def _normalize_context_mode(cls, v: Any) -> str | None:
        if v is None or v == "":
            return None
        s = str(v).strip().lower()
        if s not in ("auto", "lazy", "full"):
            raise ValueError("config.context_mode in abt.yaml must be 'auto', 'lazy', or 'full'")
        return s

    @classmethod
    def from_abt_yaml(cls, root: Path, *, cli_vars: dict[str, Any] | None = None) -> ProjectConfig:
        """Parse, ``var()``-render and strictly validate ``abt.yaml`` (compile-time only).

        ``var()`` resolves exactly like prompts (``vars.yaml`` < ``abt.yaml`` ``vars:`` <
        *cli_vars*) and a missing name is an error. Runtime code reads the compiled
        ``manifest.project_config`` instead of calling this.
        """
        raw_abt = _load_abt_yaml(root)
        raw_cfg, raw_agents, raw_approvals = _raw_sections(raw_abt)
        cfg, agents = _render_sections(raw_cfg, raw_agents, project_var_callable(root, cli_vars))

        try:
            block = _ConfigBlock.model_validate(cfg)
        except ValidationError as exc:
            raise _validation_error(exc, prefix="config") from exc
        overrides: dict[str, AgentScopedConfig] = {}
        for name, entry in agents.items():
            try:
                overrides[str(name)] = _AgentEntryBlock.model_validate(entry or {}).config
            except ValidationError as exc:
                raise _validation_error(exc, prefix=f"agents.{name}") from exc

        try:
            return cls(
                confluence_space=block.confluence.space,
                **{key: getattr(block, key) for key in MCP_TUNING_DEFAULTS},
                package_root=block.package_root or None,
                judge_model_id=block.testing.judge_model_id or None,
                judge_temperature=block.testing.judge_temperature,
                doctor_deep_max_concurrency=block.doctor.deep_max_concurrency,
                doctor_disable=block.doctor.disable,
                watch_retention=block.watch.retention,
                routing_timeout_seconds=block.routing_timeout_seconds,
                source_fetch_timeout_seconds=block.source_fetch_timeout_seconds,
                context_mode=block.context_mode,
                recursion_limit=block.recursion_limit,
                default_subagent_recursion_limit=block.default_subagent_recursion_limit,
                synthesis_model=block.synthesis_model,
                middleware=block.middleware,
                footnote=block.footnote,
                model_kwargs=block.model_kwargs,
                tool_result_cache=block.tool_result_cache,
                general_purpose_subagent=block.general_purpose_subagent,
                handlers=block.handlers,
                confirmation=block.confirmation,
                tools=block.tools,
                subagents=block.subagents,
                workflows=block.workflows,
                checkpoint=block.checkpoint,
                packages=block.packages,
                agent_overrides=overrides,
                approvals=raw_approvals,
            )
        except ValidationError as exc:
            raise _validation_error(exc, prefix="config") from exc

    def for_agent(self, agent_name: str | None) -> ProjectConfig:
        """This config with ``agents.<agent_name>.config`` applied (global → agent, agent wins)."""
        overlay = self.agent_overrides.get(agent_name) if agent_name else None
        if overlay is None:
            return self
        updates: dict[str, Any] = {}
        for key in ("recursion_limit", "default_subagent_recursion_limit"):
            # ``is not None``, not ``model_fields_set``: a manifest reloaded from JSON marks every field set.
            if getattr(overlay, key) is not None:
                updates[key] = getattr(overlay, key)
        if overlay.middleware is not None:
            # Lazy: importing abt.middleware at module load would pull its registry into ``import abt``.
            from abt.middleware.resolver import merge_middleware_layers, parse_middleware_list

            # Merge, don't replace: the agent tier overrides entries by name and inherits the rest (middleware guide).
            updates["middleware"] = merge_middleware_layers(
                parse_middleware_list(self.middleware) or [],
                parse_middleware_list(overlay.middleware) or [],
            )
        if "synthesis_model" in overlay.model_fields_set and overlay.synthesis_model is not None:
            updates["synthesis_model"] = _merge_dict(self.synthesis_model or {}, overlay.synthesis_model)
        return self.model_copy(update=updates)


def load_watch_retention(root: Path) -> WatchRetentionConfig:
    """``config.watch.retention`` from ``abt.yaml``, validated like :meth:`ProjectConfig.from_abt_yaml` does.

    ``abt watch consume`` starts without compiling a manifest, so it reads this one block directly
    (no ``var()`` rendering) instead of the compiled ``project_config``.
    """
    raw_cfg, _, _ = _raw_sections(_load_abt_yaml(root))
    try:
        return _WatchBlock.model_validate(raw_cfg.get("watch") or {}).retention
    except ValidationError as exc:
        raise _validation_error(exc, prefix="config.watch") from exc


def warn_unknown_scoped_abt_yaml_blocks(
    root: Path,
    *,
    known_agents: set[str],
) -> None:
    """Log compile-time warnings for unknown ``agents:`` entries (their ``config:`` keys are validated
    strictly by :meth:`ProjectConfig.from_abt_yaml`)."""
    raw = _load_abt_yaml(root)
    block = raw.get("agents")
    if not isinstance(block, dict):
        return
    for name in block:
        if name not in known_agents:
            logger.warning(
                "abt.yaml agents: unknown %r (ignored). Known entries: %s",
                name,
                (
                    ", ".join(sorted(known_agents))
                    if 0 < len(known_agents) <= 10
                    else (f"{len(known_agents)} entries" if len(known_agents) > 10 else "(none)")
                ),
            )
