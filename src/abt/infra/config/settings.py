"""Runtime settings with lazy singleton access."""

from functools import cache
from typing import Any, Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings

#: Single source of truth for MCP fetch tuning + offload defaults. Shared by
#: :class:`abt.project.ProjectConfig` (abt.yaml layer) and
#: :meth:`abt.runtime.effective_config.ConfigResolver.resolve_mcp_settings` (the per-invocation merge) — change a default here and every layer follows.
MCP_TUNING_DEFAULTS: dict[str, Any] = {
    # How long to reuse fetched MCP tool lists per source/workspace/config fingerprint
    # (in-process only). 0 disables caching. Use mcp_registry.clear_cache() to force refresh.
    "mcp_tool_cache_ttl_seconds": 300.0,
    # Max concurrent MCP manifest fetches per source name inside one process.
    "mcp_source_max_concurrency": 2,
    # Timeout for one MCP ``get_tools`` request. 0 disables the timeout.
    "mcp_get_tools_timeout_seconds": 20.0,
    # Retries for transient MCP ``get_tools`` failures (timeout/network hiccups).
    "mcp_get_tools_retries": 3,
    "mcp_get_tools_retry_base_ms": 200,
    # Filesystem offload threshold for large tool results.
    "min_offload_chars": 4_000,
}


class Settings(BaseSettings):
    # ── MCP ───────────────────────────────────────────────────────────────────
    # The tuning values live in ``abt.yaml`` ``config:`` only (defaults: MCP_TUNING_DEFAULTS).
    # Timeout for the entire MCP prefetch phase during a live compile.
    mcp_prefetch_timeout_seconds: float = 30.0

    # ── Confluence ────────────────────────────────────────────────────────────
    confluence_space: str = ""
    confluence_fetch_timeout_seconds: int = 5

    # ── LangGraph / orchestration ─────────────────────────────────────────────
    # LLM stream consumer: max passes over ``astream`` on transient errors (connection drops,
    # provider overload/rate-limit responses). Set to 1 to disable retrying.
    llm_stream_max_attempts: int = Field(
        default=3,
        validation_alias=AliasChoices("ABT_LLM_STREAM_MAX_ATTEMPTS"),
    )
    llm_stream_retry_min_wait_seconds: float = Field(
        default=1.0,
        validation_alias=AliasChoices("ABT_LLM_STREAM_RETRY_MIN_WAIT_SECONDS"),
    )
    llm_stream_retry_max_wait_seconds: float = Field(
        default=60.0,
        validation_alias=AliasChoices("ABT_LLM_STREAM_RETRY_MAX_WAIT_SECONDS"),
    )

    # ── Human-in-the-loop confirmation ───────────────────────────────────────
    #: ``false`` → force-disable *all* gating (CI / dev-loop escape hatch).
    #: Unset / ``true`` → honour agent frontmatter ``tools:`` confirmation entries.
    confirmation_enabled: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CONFIRMATION_ENABLED"),
    )
    #: Project-wide default subagent dispatch mode when neither frontmatter
    #: nor ``abt.yaml`` ``config.subagents.defaults.mode`` sets one. ``sync``
    #: (default) blocks the parent until the subagent finishes; ``async``
    #: dispatches via ``BackgroundSubagentMiddleware`` and returns immediately
    #: — reserve it for subagents expensive enough that blocking is wasteful.
    subagents_mode: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_SUBAGENTS_MODE"),
    )
    #: Project-wide default hard timeout (seconds) for a background subagent's
    #: run when ``abt.yaml`` ``config.subagents.defaults.timeout_seconds``
    #: doesn't set one. Defaults to 900.0 (15 minutes) — a background subagent
    #: is an ``asyncio.Task`` with no server-side owner to kill it.
    subagents_timeout_seconds: float | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_SUBAGENTS_TIMEOUT_SECONDS"),
    )
    #: Project-wide default for whether a workflow's ``tags:`` (workflows/*.yaml) merge into
    #: every node's own tags for that run. Unset/``true`` → inherit (backend-agnostic, via
    #: ``RunnableConfig["tags"]``). ``false`` → apply only to the Braintrust workflow root span
    #: instead (see ``config.workflows.defaults.tags_inherit`` in ``abt.yaml`` for the
    #: project-level default; this env var wins over it — CLI > env > abt.yaml > default).
    workflow_tags_inherit: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_WORKFLOW_TAGS_INHERIT"),
    )
    #: Default ``token_budget`` scope for every agent that doesn't declare ``scope:`` itself:
    #: ``run`` (a fresh budget each turn) or ``thread`` (one cap for a checkpointed conversation).
    token_budget_scope: Literal["run", "thread"] | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_TOKEN_BUDGET_SCOPE"),
    )
    #: Override default ``ConfirmationPolicy.approval_timeout`` (seconds) —
    #: how long the confirmation gate may wait for a human decision —
    #: across the project when unset by YAML.  Strictly human-wait only;
    #: tool-body runtime caps live on ``tool_execution_timeout`` below,
    #: under a different env-var prefix on purpose so the choke points
    #: stay separated.
    confirmation_approval_timeout: float | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CONFIRMATION_APPROVAL_TIMEOUT"),
    )
    #: Override default ``ConfirmationPolicy.on_approval_timeout``.
    confirmation_on_approval_timeout: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CONFIRMATION_ON_APPROVAL_TIMEOUT"),
    )
    #: Override default ``ConfirmationPolicy.on_missing_gate``.
    confirmation_on_missing_gate: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CONFIRMATION_ON_MISSING_GATE"),
    )

    # ── Per-tool runtime caps (independent of confirmation) ──────────────────
    #: Override default ``ToolRuntimePolicy.execution_timeout`` (seconds) —
    #: how long any tool body may run before the middleware cancels it
    #: and returns a terminal error ToolMessage.  Applies to every tool
    #: on every agent (not just approval-gated ones); per-tool frontmatter
    #: wins.  Intentionally under a ``TOOL_`` prefix instead of
    #: ``CONFIRMATION_`` to reflect that runtime caps are a distinct
    #: concern and to keep the doc choke points separate.
    tool_execution_timeout: float | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_TOOL_EXECUTION_TIMEOUT"),
    )

    # ── External-approval HITL (abt dispatch) ────────────────────────────────
    #: Master on/off for external approvals. Overrides ``approvals.enabled`` in abt.yaml.
    approvals_enabled: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_APPROVALS_ENABLED"),
    )
    #: Override default approval resource name. Overrides ``approvals.default`` in abt.yaml.
    approvals_default: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_APPROVALS_DEFAULT"),
    )
    #: Bypass mode env var (CLI ``--bypass-approvals`` takes precedence). Values: ``approve`` | ``deny``.
    bypass_approvals: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_BYPASS_APPROVALS"),
    )

    # ── Tool result cache ───────────────────────────────────────────────────
    #: When ``False``, disable per-run tool result cache even if YAML enables it.
    #: When ``True``, enable only if YAML does not set ``enabled`` (fill-in).
    #: Unset = YAML only. Default when neither env nor YAML: disabled.
    tool_result_cache_enabled: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_TOOL_RESULT_CACHE_ENABLED"),
    )

    # ── Token audit callback ──────────────────────────────────────────────────
    token_audit_warning_threshold: int = 150_000

    # ── Checkpoint backend ────────────────────────────────────────────────────
    #: Force checkpoint backend regardless of project config. ENV: ABT_CHECKPOINT_BACKEND.
    checkpoint_backend: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CHECKPOINT_BACKEND"),
    )
    #: Override SQLite DB path. ENV: ABT_CHECKPOINT_SQLITE_PATH.
    checkpoint_sqlite_path: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CHECKPOINT_SQLITE_PATH"),
    )
    #: Bedrock AgentCore memory_id. ENV: ABT_CHECKPOINT_BEDROCK_MEMORY_ID.
    checkpoint_bedrock_memory_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CHECKPOINT_BEDROCK_MEMORY_ID"),
    )
    #: Bedrock AgentCore actor_id. ENV: ABT_CHECKPOINT_BEDROCK_ACTOR_ID.
    checkpoint_bedrock_actor_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CHECKPOINT_BEDROCK_ACTOR_ID"),
    )
    #: Bedrock AgentCore AWS region. ENV: ABT_CHECKPOINT_BEDROCK_REGION.
    checkpoint_bedrock_region: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ABT_CHECKPOINT_BEDROCK_REGION"),
    )

    # ── Compile behavior ────────────────────────────────────────────────────────
    # ABT_PARTIAL_PARSE / ABT_LAZY_CONTEXT are owned by
    # FLAG_REGISTRY (abt.commands.flags) via abt.infra.env.env_flag_value — not here.
    #: Mock external context fetches for offline dev (ABT_MOCK_EXTERNAL_CONTEXT=1).
    mock_external_context: bool = Field(
        default=False,
        validation_alias=AliasChoices("ABT_MOCK_EXTERNAL_CONTEXT"),
    )
    #: Timeout in seconds for external context fetches (ABT_CONTEXT_FETCH_TIMEOUT).
    context_fetch_timeout: float = Field(
        default=60.0,
        validation_alias=AliasChoices("ABT_CONTEXT_FETCH_TIMEOUT"),
    )
    #: Max attempts for transient remote-skill fetch failures, e.g. GitHub 5xx/403-rate-limit/429
    #: (ABT_SKILL_FETCH_MAX_ATTEMPTS). Kept generous: a fleet of ephemeral per-run compiles can all
    #: hit the same repo/path concurrently and trip GitHub's secondary rate limiting.
    skill_fetch_max_attempts: int = Field(
        default=5,
        ge=1,
        validation_alias=AliasChoices("ABT_SKILL_FETCH_MAX_ATTEMPTS"),
    )
    #: Max delegation depth for recursive subagent spawning (ABT_MAX_DELEGATION_DEPTH).
    max_delegation_depth: int = Field(
        default=10,
        ge=1,
        validation_alias=AliasChoices("ABT_MAX_DELEGATION_DEPTH"),
    )
    #: Default context rendering mode: auto | lazy | full (ABT_CONTEXT_MODE).
    context_mode: str = Field(
        default="",
        validation_alias=AliasChoices("ABT_CONTEXT_MODE"),
    )
    #: Write full conversation artifacts after each run (ABT_WRITE_CONVERSATION_ARTIFACTS=0 to disable).
    write_conversation_artifacts: bool = Field(
        default=True,
        validation_alias=AliasChoices("ABT_WRITE_CONVERSATION_ARTIFACTS"),
    )

    # ── Runtime directories ───────────────────────────────────────────────────
    # Explicit package root override via PACKAGE_ROOT.
    # Empty string is treated as "unset" and falls back to auto-detection.
    package_root: str | None = None


@cache
def get_settings() -> Settings:
    return Settings()


def reset_settings() -> None:
    get_settings.cache_clear()
