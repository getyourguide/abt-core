"""Shared agent metadata (``AgentSpecCore``) for disk ``AgentNode`` and manifest ``AgentResource``.

Single source of truth for name, model settings, tooling lists, tags, mode, and guardrail
fields so compile and runtime paths do not drift.
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from abt.checkpoint.spec import CheckpointConfig
from abt.infra.config.rule_ids import normalize_rule_ids
from abt.infra.io.path_sanitize import safe_path_segment

#: Frontmatter keys that may use ``{{ var() }}``; extracted before validation and rendered at compile.
TEMPLATABLE_SPEC_FIELDS: frozenset[str] = frozenset(
    {
        "model_id",
        "temperature",
        "recursion_limit",
        "output_schema",
    }
)

_FIELD_DEFAULTS_WHEN_TEMPLATED: dict[str, Any] = {
    "model_id": None,
    "temperature": None,
    "recursion_limit": None,
    "output_schema": None,
}


def _contains_jinja_scalar(value: Any) -> bool:
    return isinstance(value, str) and "{{" in value


#: Keys an agent's ``approvals:`` block is read for (resource, options, approver ACL, bypass).
AGENT_APPROVALS_KEYS: frozenset[str] = frozenset({"use", "options", "allowed_approvers", "bypass"})


#: Fields serialized from both :class:`AgentNode` and :class:`AgentResource` for the shared spec.
AGENT_SPEC_CORE_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "description",
        "model_id",
        "temperature",
        "model_kwargs",
        "tools",
        "skills",
        "tags",
        "meta",
        "recursion_limit",
        "synthesis_model",
        "output_schema",
        "access",
        "group",
        "middleware",
        "expose_fs_tools",
        "tool_confirmations",
        "tool_runtime_specs",
        "general_purpose_subagent",
        "loom_remote",
        "retrievers",
        "transformers",
        "checkpoint",
        "approvals",
        "doctor",
    }
)


class DoctorConfig(BaseModel):
    """``doctor:`` frontmatter block: per-agent opt-outs for ``abt doctor``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Rule ids whose findings are dropped for this agent. An id that matches no rule is inert, so a
    #: typo shows up as the finding it was meant to silence still being reported.
    disable: list[str] = Field(default_factory=list)

    # A bare string is the natural YAML slip; rejecting it would drop the whole agent over an advisory key.
    _normalize_ids = field_validator("disable", mode="before")(normalize_rule_ids)


class ToolConfirmationSpec(BaseModel):
    """Per-tool *confirmation* spec as declared in agent frontmatter ``tools:`` entries.

    Scope is strictly human-in-the-loop: "does this tool need approval,
    and how long may the human take?".  Tool-body runtime caps live on
    the separate :class:`ToolRuntimeSpec` — the per-tool YAML blob may
    carry fields for both, but we split at the model layer so each
    config surface has a single obvious owner.

    Fields not set here inherit from project ``config.confirmation.defaults``,
    then ``ABT_CONFIRMATION_*`` env vars, then framework defaults.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: When ``False``, this tool is explicitly opted-out even if a map entry exists.
    confirmation_required: bool = True
    #: Seconds to wait for human response; ``None`` = wait forever.  Must be > 0 and finite when set.
    approval_timeout: float | None = None
    #: What to do when the approval gate times out.  ``None`` inherits
    #: from project / env / framework defaults.
    on_approval_timeout: Literal["deny", "approve"] | None = None
    #: What to do when ``current_confirmation_gate`` is ``None`` (headless run).  ``None`` inherits defaults.
    on_missing_gate: Literal["deny", "approve", "raise"] | None = None

    @field_validator("approval_timeout")
    @classmethod
    def _positive_finite_when_set(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if value <= 0 or not math.isfinite(value):
            raise ValueError("approval_timeout must be a positive finite number when set")
        return value


class ToolRuntimeSpec(BaseModel):
    """Per-tool *runtime* spec — tool-body execution caps, independent of approval.

    This class exists as the type-level choke point that enforces the
    separation-of-concerns the user-facing config surface promises:
    anything runtime-related (hard timeout today; retries, max
    concurrency, … tomorrow) lives here, and nothing in
    :class:`ToolConfirmationSpec` can read it, so an accidental edit
    cannot conflate "human wait" and "tool body wait".

    Fields unset here inherit from project ``config.tools.defaults``,
    then the matching ``ABT_TOOL_*`` env vars, then framework defaults
    (no cap).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Seconds the tool body itself may run; ``None`` = inherit from
    #: project / env defaults; project default = framework default = no
    #: cap.  Must be > 0 and finite when set.  Starts fresh every time
    #: the tool is invoked, so approval-wait time (if any) is never
    #: counted against it.
    execution_timeout: float | None = None

    @field_validator("execution_timeout")
    @classmethod
    def _positive_finite_when_set(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if value <= 0 or not math.isfinite(value):
            raise ValueError("execution_timeout must be a positive finite number when set")
        return value


class LoomRemoteSpec(BaseModel):
    """Marks an upstream loom agent as *remote* — invoked over HTTP, not run locally.

    Set by :func:`abt.loom.resolver.resolve_loom` for registry entries with
    ``mode: remote``. Its presence on an :class:`AgentNode` makes the delegation
    builder synthesise an HTTP submit-and-poll runnable instead of building the
    agent locally (which would need the producer's MCP defs + secrets).
    """

    model_config = ConfigDict(extra="forbid")

    #: Base URL of the producer's ``abt watch consume --serve-api`` service.
    endpoint: str
    #: The upstream agent's own (unqualified) name — the ``{name}`` in the invoke URL.
    agent_name: str
    #: Name of the env var holding the producer's bearer token, resolved at runtime.
    #: ``None`` = no auth header. The token value is never stored in the manifest.
    auth_token_env: str | None = None
    #: Max seconds to wait for a remote call (submit + poll). ``None`` = default (600s).
    timeout_seconds: float | None = None


class ResourceRef(BaseModel):
    """One reference to a standalone resource (``sources:``/``exposures:``/``retrievers:``/
    ``transformers:``) from agent frontmatter, or a workflow's ``trigger:``.

    Accepts the one binding syntax used tool-wide (dbt-`needs:`-shaped): a bare string is a
    plain reference with no binding vars; a single-key mapping ``{ref_name: {...}}`` binds
    per-reference vars at the ref site — the shared resource file under ``sources/`` etc.
    holds only the reusable connection skeleton, never the binding.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: str
    vars: dict[str, Any] = Field(default_factory=dict)


def _extract_ref_vars(cfg: dict[str, Any]) -> dict[str, Any]:
    """Unwrap an optional ``{vars: {...}}`` wrapper so both documented shapes parse identically.

    ``- ticket: {id: "..."}`` and ``trigger: {support_event: {vars: {id: "..."}}}`` are the same
    binding syntax — when the mapping's only key is literally ``vars``, treat its
    value as the vars dict; otherwise the mapping itself *is* the vars dict.
    """
    if set(cfg.keys()) == {"vars"}:
        inner = cfg["vars"]
        if inner is None:
            return {}
        if not isinstance(inner, dict):
            raise ValueError("'vars:' must be a mapping")
        return inner
    return cfg


def _vars_mapping(value: Any, field_name: str, ref: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} entry {ref!r} — vars must be a mapping or null, got {type(value).__name__}")
    return dict(value)


def _coerce_resource_ref(item: Any, *, field_name: str) -> ResourceRef:
    if isinstance(item, ResourceRef):
        return item
    if isinstance(item, str):
        stripped = item.strip()
        if not stripped:
            raise ValueError(f"{field_name} entries must be non-empty strings")
        return ResourceRef(ref=stripped)
    if isinstance(item, dict):
        # Round-trip shape: ``AgentNode.model_dump_agent_spec_core()`` (used to build
        # ``AgentResource``, and ``AgentResource.model_dump_agent_spec_core()`` to rebuild
        # ``AgentNode``) dumps a nested ``ResourceRef`` to its own field shape
        # ``{"ref": ..., "vars": {...}}`` — accept that as-is; it is not the user-facing
        # single-key binding mapping below (whose one key is the ref *name*, not "ref").
        # The ``isinstance(..., str)`` guard disambiguates from the vanishingly unlikely
        # case of a resource literally named "ref" bound via ``{ref: {vars...}}``.
        if set(item.keys()) <= {"ref", "vars"} and isinstance(item.get("ref"), str):
            return ResourceRef(ref=item["ref"], vars=_vars_mapping(item.get("vars"), field_name, item["ref"]))
        if len(item) != 1:
            raise ValueError(
                f"{field_name} entry {item!r} must be a bare string or a single-key mapping {{ref_name: {{vars...}}}}"
            )
        name, cfg = next(iter(item.items()))
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{field_name} entry {item!r} — ref name must be a non-empty string")
        if cfg is None:
            cfg = {}
        if not isinstance(cfg, dict):
            raise ValueError(f"{field_name} entry {name!r} — vars must be a mapping or null, got {type(cfg).__name__}")
        return ResourceRef(ref=name.strip(), vars=_extract_ref_vars(cfg))
    raise ValueError(
        f"Invalid {field_name} entry {item!r} — expected a string or a single-key mapping {{ref_name: {{vars}}}}"
    )


def _normalize_resource_ref_list(value: Any, *, field_name: str) -> list[ResourceRef]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of strings or single-key mappings")
    return [_coerce_resource_ref(item, field_name=field_name) for item in value]


def _normalize_optional_resource_ref(value: Any, *, field_name: str) -> ResourceRef | None:
    if value is None:
        return None
    return _coerce_resource_ref(value, field_name=field_name)


def normalize_tags(value: list[str]) -> list[str]:
    """Validate and normalize a raw ``tags:`` list: non-empty stripped strings only.

    Shared by :class:`AgentSpecCore` (agent-level ``tags:``) and
    :class:`~abt.workflows.schema.RawWorkflowDef` (workflow-level ``tags:``) — one rule,
    enforced once.
    """
    result: list[str] = []
    for v in value:
        if not isinstance(v, str):
            raise ValueError("each tag must be a string")
        stripped = v.strip()
        if not stripped:
            raise ValueError("tags must not be empty strings")
        result.append(stripped)
    return result


class AgentSpecCore(BaseModel):
    """Metadata common to a parsed agent file and its compiled manifest row."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str
    description: str
    model_id: str | None = None
    temperature: float | None = None
    model_kwargs: dict[str, Any] | None = None
    tools: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    #: Free-form static key/value pairs stamped onto this agent's trace span metadata
    #: (Braintrust/LangSmith/any LangChain-callback backend) via ``RunnableConfig["metadata"]``.
    #: No validation beyond dict coercion — same posture as ``model_kwargs``.
    meta: dict[str, Any] = Field(default_factory=dict)
    recursion_limit: int | None = None
    #: Optional dedicated model for all graceful-exit synthesis; overrides project ``config.synthesis_model``.
    synthesis_model: dict[str, Any] | None = None
    #: Structured output contract. Either a dotted path to a Pydantic model under ``paths.contracts``
    #: (e.g. ``summary.SummaryResponse``) or an inline JSON Schema dict with ``properties``.
    #: Resolved at build time; enables LangChain ``response_format`` and post-run ``model_validate``.
    output_schema: str | dict[str, Any] | None = None
    #: Access level (dbt-style): ``public`` = consumable by other projects via Loom;
    #: ``protected`` (default) = local-only, activatable by any in-project agent;
    #: ``private`` = local-only and, when a ``group`` is set, activatable only by agents in the same group.
    access: str = "protected"
    #: Optional group label. Organizes the docs Catalog and, when this agent sets
    #: ``access: private``, scopes which agents may delegate to it via ``subagents:`` (same-group only).
    group: str | None = None
    #: Set for loom ``mode: remote`` upstreams — invoke over HTTP instead of running locally. See :class:`LoomRemoteSpec`.
    loom_remote: LoomRemoteSpec | None = None
    #: Declarative middleware stack. Inherits from higher layers; overrides by name.
    middleware: list[dict[str, Any]] | None = None
    #: When ``False``, mount :class:`~deepagents.middleware.filesystem.FilesystemMiddleware` for
    #: workspace routing but do not surface ``read_file`` / ``ls`` / ``glob`` to the model.
    #: ``None`` inherits role default (``True`` for supervisors, ``False`` for leaf/delegation subagents).
    expose_fs_tools: bool | None = None
    #: Whether the Deep Agents general-purpose subagent is auto-injected for this agent.
    #: ``None`` inherits the project default (``abt.yaml`` ``config.general_purpose_subagent``);
    #: ``false`` disables it; ``true`` forces it on even if the project default disables it.
    #: Only applies to delegation agents (those that use ``create_deep_agent``).
    general_purpose_subagent: bool | None = None
    #: Per-tool confirmation policies declared inline in ``tools:`` (populated by :class:`~abt.runtime.agent_node.AgentNode`
    #: from the mixed-list frontmatter syntax; already-dict form used by manifest round-trip).
    tool_confirmations: dict[str, ToolConfirmationSpec] = Field(default_factory=dict)
    #: Per-tool runtime specs (execution-timeout today, room for retries /
    #: concurrency later).  Populated from the same ``tools:`` frontmatter
    #: blob as ``tool_confirmations`` but stored in a separate dict so the
    #: two concerns never share a model and cannot be conflated by accident.
    tool_runtime_specs: dict[str, ToolRuntimeSpec] = Field(default_factory=dict)
    #: ``{{ var() }}`` templates extracted from :data:`TEMPLATABLE_SPEC_FIELDS` before validation;
    #: rendered at compile into concrete spec values (not stored in manifest JSON).
    raw_var_templates: dict[str, str] = Field(default_factory=dict, repr=False)
    #: Retriever refs that enrich this agent's last user turn (RAG) before its model call.
    retrievers: list[ResourceRef] = Field(default_factory=list)
    #: Transformer refs applied to this agent's output before it composes its final result.
    transformers: list[ResourceRef] = Field(default_factory=list)
    #: ``checkpoint:`` block from frontmatter. Entry-agent-only at run time;
    #: a dependency's own copy is ignored when it runs as part of someone else's closure.
    checkpoint: CheckpointConfig | None = None
    #: Raw ``approvals:`` block from frontmatter. Entry-agent-only at run time.
    approvals: dict[str, Any] | None = None
    #: ``doctor:`` block from frontmatter; read by ``abt doctor`` only.
    doctor: DoctorConfig | None = None

    @field_validator("retrievers", "transformers", mode="before")
    @classmethod
    def _resource_ref_lists(cls, value: Any, info: Any) -> list[ResourceRef]:
        return _normalize_resource_ref_list(value, field_name=info.field_name)

    @field_validator("access", mode="before")
    @classmethod
    def _access_enum(cls, value: Any) -> str:
        if value is None:
            return "protected"
        v = str(value).strip().lower()
        if v not in ("private", "protected", "public"):
            raise ValueError("access must be one of 'private', 'protected', 'public'")
        return v

    @field_validator("group")
    @classmethod
    def _group_non_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = str(value).strip()
        return stripped or None

    @model_validator(mode="before")
    @classmethod
    def _reject_run_timeout_minutes(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("run_timeout_minutes") is not None:
            raise ValueError(
                "run_timeout_minutes is not supported; use middleware: [{run_timeout: {graceful_timeout_seconds: N}}]."
            )
        return data

    @model_validator(mode="before")
    @classmethod
    def _reject_stale_guardrail_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        stale = {"graceful_timeout_seconds", "hard_timeout_seconds", "max_model_calls", "max_total_tokens"}
        found = stale.intersection(data)
        if found:
            raise ValueError(
                f"Stale guardrail fields in agent frontmatter: {sorted(found)}. "
                "Use middleware: [{run_timeout: ...}, {model_call_limit: ...}, {token_budget: ...}] instead."
            )
        return data

    @model_validator(mode="before")
    @classmethod
    def _normalize_and_extract_var_templates(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for key in ("tools", "skills"):
            if data.get(key) is None:
                data[key] = []
        templates: dict[str, str] = {}
        for field in TEMPLATABLE_SPEC_FIELDS:
            if field not in data:
                continue
            val = data[field]
            if _contains_jinja_scalar(val):
                templates[field] = str(val)
                data[field] = _FIELD_DEFAULTS_WHEN_TEMPLATED[field]
        if templates:
            data["raw_var_templates"] = templates
        return data

    @field_validator("tags")
    @classmethod
    def _tags_non_empty_strings(cls, value: list[str]) -> list[str]:
        return normalize_tags(value)

    @field_validator("name")
    @classmethod
    def _name_safe_segment(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must be non-empty")
        if stripped != safe_path_segment(stripped):
            raise ValueError(
                f"name must be a safe path segment (got {value!r}); "
                "use only [A-Za-z0-9._-] and avoid '..' or leading dots"
            )
        return stripped

    @field_validator("tools", "skills")
    @classmethod
    def _list_of_strings(cls, value: list[str]) -> list[str]:
        if not all(isinstance(v, str) for v in value):
            raise ValueError("must be a list of strings")
        return value

    @field_validator("recursion_limit", mode="before")
    @classmethod
    def _recursion_limit_reject_bool(cls, value: Any) -> Any:
        # YAML ``true`` would otherwise coerce to 1 and starve the agent of graph steps.
        if isinstance(value, bool):
            raise ValueError("recursion_limit must be an integer, not a boolean")
        return value

    @field_validator("recursion_limit")
    @classmethod
    def _recursion_limit_optional_positive(cls, value: int | None) -> int | None:
        if value is None:
            return None
        v = int(value)
        if v < 1:
            raise ValueError("recursion_limit must be >= 1 when set")
        return v

    @field_validator("model_id", mode="before")
    @classmethod
    def _model_id_normalize(cls, value: Any) -> str | None:
        if value is None:
            return None
        stripped = str(value).strip()
        return stripped if stripped else None

    @field_validator("middleware", mode="before")
    @classmethod
    def _middleware_list_of_dicts(cls, value: Any) -> list[dict[str, Any]] | None:
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError(
                f"middleware must be a list of entries like '- name: {{config}}', got {type(value).__name__}"
            )
        result: list[dict[str, Any]] = []
        for i, item in enumerate(value):
            if isinstance(item, str):
                item = {item: {}}
            if not isinstance(item, dict):
                raise ValueError(
                    f"middleware[{i}]: expected a mapping like '- name: {{config}}', "
                    f"got {type(item).__name__}: {item!r}"
                )
            if len(item) != 1:
                keys = list(item.keys())
                raise ValueError(
                    f"middleware[{i}]: each entry must have exactly one key (the middleware name), "
                    f"got {len(keys)} keys: {keys}"
                )
            name = next(iter(item))
            config = item[name]
            if config is not None and not isinstance(config, dict):
                raise ValueError(
                    f"middleware[{i}] '{name}': config must be a mapping, got {type(config).__name__}. "
                    f"Use '- {name}:\\n      key: value' syntax"
                )
            result.append({name: config if config is not None else {}})
        return result

    @field_validator("output_schema")
    @classmethod
    def _output_schema_coerce(cls, value: Any) -> str | dict[str, Any] | None:
        if value is None:
            return None
        if isinstance(value, type):
            from pydantic import BaseModel as _BM

            if value is not _BM and issubclass(value, _BM):
                return f"{value.__module__}.{value.__qualname__}"
            raise ValueError("output_schema class must be a Pydantic BaseModel subclass")
        if isinstance(value, dict):
            return value
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                "output_schema must be a dotted path string like 'summary.SummaryResponse' "
                "or an inline JSON Schema dict with properties"
            )
        return value.strip()

    def model_dump_agent_spec_core(self) -> dict[str, Any]:
        """Subset for building the sibling representation (node ↔ resource)."""
        return self.model_dump(include=AGENT_SPEC_CORE_FIELDS)


__all__ = [
    "AGENT_SPEC_CORE_FIELDS",
    "TEMPLATABLE_SPEC_FIELDS",
    "AgentSpecCore",
    "LoomRemoteSpec",
    "ResourceRef",
    "ToolConfirmationSpec",
    "ToolRuntimeSpec",
    "normalize_tags",
]
