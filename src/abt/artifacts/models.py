"""Serialisable manifest models for abt (compiled artifact DTOs)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from abt.bench.models import Benchmark
from abt.contracts.handlers import HandlerResource, HandlerUseSiteRef, ProjectHandlersConfig
from abt.contracts.tools import ToolImportFailure, ToolResource
from abt.exposures import ExposureResource
from abt.project import ProjectConfig
from abt.retrievers.discovery import RetrieverResource as StandaloneRetrieverResource
from abt.runtime.agent_spec import AgentSpecCore
from abt.sources import SourceResource
from abt.transformers.discovery import TransformerResource as StandaloneTransformerResource
from abt.triggers import TriggerResource as StandaloneTriggerResource
from abt.workflows import WorkflowResource

#: Bump when the schema changes, so a stale ``partial_parse.msgpack`` is discarded instead of half-read, and
#: a manifest file written by an older abt (``--manifest``) is refused instead of run without what it lacks.
#: v2: sources and exposures record ``deferred_config``, the config strings rendered at run time.
SCHEMA_VERSION = "v2"

# ---------------------------------------------------------------------------
# Serialisable models (no Path objects -- only plain Python types)
# ---------------------------------------------------------------------------


class ManifestMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    abt_version: str
    schema_version: str = SCHEMA_VERSION
    generated_at: str  # ISO-8601
    invocation_id: str  # uuid4
    project_name: str
    default_model: str = ""  # profile model for display fallback
    #: Names of env vars ``env_var()`` resolved during compile (values are never stored);
    #: the partial-parse cache hashes their current values to detect changes.
    env_vars: list[str] = Field(default_factory=list)


class ActivatesRef(BaseModel):
    """One entry in an agent's ``activates`` list with optional override values."""

    model_config = ConfigDict(frozen=True)

    name: str
    model_id_override: str | None = None
    temperature_override: float | None = None
    recursion_limit_override: int | None = None
    #: Per-reference upstream delegation depth for a loom dep (``None`` = unbounded).
    depth_override: int | None = None
    #: Per-reference dispatch mode override (``"sync"``/``"async"``), unvalidated here —
    #: validated downstream by :func:`abt.runtime.effective_config.resolve_subagent_mode`.
    mode_override: str | None = None


class ContextResource(BaseModel):
    """One resolved context document (local ``context/**/*.md`` or external fetch)."""

    model_config = ConfigDict(frozen=True)

    name: str
    provider: str  # "local" | "confluence" | "s3" | "github" | ...
    source: str
    content: str
    used_by: list[str] = Field(default_factory=list)


class AgentResource(AgentSpecCore):
    """Serialisable representation of a parsed agent (mirrors dbt's compiled node).

    Shares :class:`~abt.runtime.agent_spec.AgentSpecCore` with :class:`~abt.runtime.agent_node.AgentNode`;
    add manifest-only paths, compiled prompts, and resolved ``activates`` / few-shot bodies.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    unique_id: str  # "agent.<project_name>.<name>"
    source_path: str  # relative to project root
    #: Origin of this agent: "local" for project-owned, "loom:<upstream>" for cross-project.
    origin: str = "local"
    #: Access level (dbt-style): ``public`` = Loom-consumable; ``protected`` (default) = local-only,
    #: activatable by any in-project agent; ``private`` = same-``group`` activation only *when a
    #: group is set* (private with no group is unrestricted — non-breaking for existing projects).
    access: str = "protected"
    #: Optional group label — organizes the docs Catalog and scopes ``access: private`` activation.
    group: str | None = None
    activates: list[ActivatesRef] = Field(default_factory=list)
    few_shots: list[str] = Field(default_factory=list)  # file contents, already read
    #: Markdown body before template expansion; empty for ``.py`` agents. Needed to
    #: re-extract ``context.*()`` refs (e.g. for selective/lazy compile); not runnable as-is.
    raw_system_prompt: str = ""
    #: Rendered prompt actually sent to the LLM when file tools ARE available: large
    #: ``context.*()`` content is replaced with a ``/workspace/context/...`` file pointer
    #: instead of being inlined (the agent reads it via a file tool at its own discretion).
    runtime_system_prompt: str = ""
    #: Rendered prompt actually sent to the LLM when file tools are NOT available: context
    #: content is inlined instead of pointer-referenced, and — unlike ``system_prompt`` below —
    #: is subject to each ``context.*(max_chars=...)`` truncation, since this variant must fit
    #: in the prompt itself with no file-tool fallback.
    runtime_system_prompt_no_file_tools: str = ""
    #: Manifest/docs-facing snapshot: rendered with context content always inlined in full
    #: (never a file pointer, never ``max_chars``-truncated), so external tooling reading
    #: manifest.json sees the complete prompt. Empty for ``.py`` agents (no markdown body to
    #: snapshot — see ``runtime_system_prompt`` for what actually runs). In the common case
    #: (no ``context.*()`` refs, or refs with no configured ``max_chars``) this is byte-identical
    #: to ``runtime_system_prompt_no_file_tools``, but the two are not interchangeable.
    system_prompt: str
    #: Merged + validated ``on_success`` handler chain (project defaults first, then frontmatter).
    on_success: list[HandlerUseSiteRef] = Field(default_factory=list)
    #: Merged + validated ``on_failure`` handler chain (project defaults first, then frontmatter).
    on_failure: list[HandlerUseSiteRef] = Field(default_factory=list)
    #: Whether this agent's prompts were actually rendered by the compile that produced
    #: this manifest. Mirrors dbt's ``CompiledResource.compiled`` flag: a selective compile
    #: (``-s``) still emits every agent, but only the selector's closure is compiled.
    #: Defaults to ``True`` so manifests that omit this field decode as fully compiled.
    compiled: bool = True

    @property
    def is_runnable(self) -> bool:
        """Whether the runtime has everything it needs to execute this agent.

        Mirrors the fallback ladder in
        :func:`~abt.artifacts.compile_workflow.phase_agents.resource_to_node`; keep the two
        in sync. ``raw_system_prompt`` deliberately does not count — it is the pre-template
        body (unrendered Jinja, unresolved ``context.*()`` refs), so running it would produce
        a plausible wrong answer instead of an error.
        """
        if not self.compiled:
            return False
        if self.loom_remote is not None:
            return True  # executes over HTTP; carries no local prompt by design
        if self.origin == "local" and self.source_path.endswith(".py"):
            return True  # `.py` agents compute their prompt at import time
        return bool(self.runtime_system_prompt or self.system_prompt)


class SkillResource(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    path: str
    source: str  # "local" or submodule name
    description: str = ""
    keywords: list[str] = Field(default_factory=list)
    content: str = ""
    allowed_tools: list[str] = Field(default_factory=list)


class PromptResource(BaseModel):
    """Plain-text user-message template from ``prompts/**/*.md``.

    *name* defaults to the file's stem — its directory under ``prompts/`` is
    irrelevant, same as ``agents/`` (e.g. ``oncall`` for both
    ``prompts/oncall.md`` and ``prompts/playbooks/oncall.md``). A file may
    override this with an explicit ``name:`` in a leading YAML frontmatter
    block (same pattern as agents/sources/exposures).
    """

    model_config = ConfigDict(frozen=True)

    unique_id: str  # "prompt.<project_name>.<name>"
    name: str
    source_path: str  # relative to project root
    content: str
    #: Prompt content pre-rendered at compile time.
    compiled_content: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)


class PromptSchemaEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)


class McpToolInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    description: str = ""


class McpResource(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    transport: str
    url: str
    tools: list[McpToolInfo] = Field(default_factory=list)


class JudgeAssertionRecord(BaseModel):
    """One check in a compiled test case (for manifest / docs)."""

    model_config = ConfigDict(frozen=True)

    #: The check: ``says``, ``contains``, ``golden``, ...
    type: str
    #: ``says`` statement (or the ``golden`` statement and its baseline file).
    criteria: str = ""
    #: Judge model for ``says`` / ``golden`` (resolved at compile time).
    model_id: str = ""
    temperature: float | None = None
    #: What the other checks check, as written (``contains`` text, tool name, ``route = 'refund'``, ...).
    value: str = ""


class SuiteCaseRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    prompt: str
    assertions: list[JudgeAssertionRecord] = Field(default_factory=list)


class AgentTestSuiteManifest(BaseModel):
    """Tests for one agent (merged from all suite files that define that agent)."""

    model_config = ConfigDict(frozen=True)

    agent: str
    tests: list[SuiteCaseRecord] = Field(default_factory=list)


class CompiledProjectConfig(ProjectConfig):
    """``abt.yaml`` project config as stored on the manifest — the runtime's only view of it.

    Same shape as :class:`~abt.project.ProjectConfig` (``var()``-rendered, validated), except
    ``handlers`` is resolved against the handler registry at compile time.
    """

    handlers: ProjectHandlersConfig = Field(default_factory=ProjectHandlersConfig)  # type: ignore[assignment]


class WritableManifest(BaseModel):
    """Complete compiled project state -- single source of truth for tooling.

    Mirrors dbt-core's WritableManifest: ``AgentResource`` rows share
    :class:`~abt.runtime.agent_spec.AgentSpecCore` with disk-parsed
    :class:`~abt.runtime.agent_node.AgentNode`; manifest agents omit ``Path`` fields
    and carry compiled prompts instead.
    Use :func:`enrich_manifest_for_docs` to add docs-only metadata before
    HTML rendering.
    """

    metadata: ManifestMetadata
    agents: dict[str, AgentResource]
    parent_map: dict[str, list[str]]  # agent -> agents it depends on
    child_map: dict[str, list[str]]  # agent -> agents that list it under subagents:
    skills: list[SkillResource]
    mcps: list[McpResource]
    contexts: list[ContextResource] = Field(default_factory=list)
    test_suites: list[AgentTestSuiteManifest] = Field(default_factory=list)
    sources: dict[str, SourceResource] = Field(default_factory=dict)
    exposures: dict[str, ExposureResource] = Field(default_factory=dict)
    #: Named user-message templates from ``prompts/**/*.md`` (relative path sans ``.md`` = key).
    prompts: dict[str, PromptResource] = Field(default_factory=dict)
    #: Standalone ``retrievers/*.yaml``, referenced by name from an agent's ``retrievers:`` list.
    retrievers: dict[str, StandaloneRetrieverResource] = Field(default_factory=dict)
    #: Standalone ``transformers/*.yaml``, referenced by name from an agent's ``transformers:`` list.
    transformers: dict[str, StandaloneTransformerResource] = Field(default_factory=dict)
    #: Standalone ``triggers/*.yaml``. ``enabled: false`` by default — dormant
    #: until a workflow's ``trigger:`` references it and it is hand-armed.
    triggers: dict[str, StandaloneTriggerResource] = Field(default_factory=dict)
    #: Discovered handler classes under ``paths.handlers`` keyed by class name.
    handlers: dict[str, HandlerResource] = Field(default_factory=dict)
    #: Python tools from ``paths.tools`` and installed packages, keyed by tool name. Runtime imports a
    #: tool's module from here on first use; compile checks agents' ``tools:`` against it.
    tools: dict[str, ToolResource] = Field(default_factory=dict)
    #: Tool modules that failed to import at compile; their tools are absent from ``tools``.
    tool_import_errors: list[ToolImportFailure] = Field(default_factory=list)
    #: Compiled ``abt.yaml`` ``config:`` (+ ``approvals:``, ``agents.*.config`` overlays) —
    #: runtime reads project settings from here, never from ``abt.yaml``.
    project_config: CompiledProjectConfig = Field(default_factory=CompiledProjectConfig)
    #: ``workflows/*.yaml`` — the single topology surface. ``WorkflowResource`` is the sole
    #: source of truth for workflow topology; agent nodes are never mutated with workflow edges.
    workflows: dict[str, WorkflowResource] = Field(default_factory=dict)
    #: ``benchmarks/*.yaml`` keyed by file name, checked against this manifest. Empty for a
    #: selective compile (`-s`), which only has a slice of the workflow graph.
    benchmarks: dict[str, Benchmark] = Field(default_factory=dict)

    @property
    def fully_compiled(self) -> bool:
        """Whether every agent in this manifest is runnable.

        Stronger than "every ``compiled`` flag is ``True``": an agent can be marked
        ``compiled=True`` yet still lack a usable prompt (e.g. published with
        ``strip_prompts: true``), in which case it is not runnable either. This property
        is ``False`` whenever a selective (``-s``) compile left agents unrendered, or when
        any agent's ``compiled=True`` claim isn't backed by an actual prompt/remote/`.py`.
        """
        return all(a.is_runnable for a in self.agents.values())
