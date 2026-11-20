"""CheckpointSpec: merged configuration for a single run's checkpointing."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CheckpointConfig(BaseModel):
    """One declared ``checkpoint:`` block (``abt.yaml`` ``config.checkpoint`` or agent frontmatter).

    Unset fields inherit from the lower layer when merged by :func:`build_checkpoint_spec`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    thread_id: str | None = None
    #: Workflow-level pin: only this source's key is used when composing.
    primary_source: str | None = None


class CheckpointSpec(BaseModel):
    """Resolved checkpoint configuration for one run.

    All layers (CLI → ENV → workflow → project → default) are merged by the
    caller *before* constructing this object.  The orchestrator treats this as
    the single source of truth.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    #: Backend name: ``"memory"`` | ``"sqlite"`` | ``"bedrock_agentcore"`` | plugin.
    backend: str = "memory"
    #: Backend-specific kwargs (path, memory_id, actor_id, …).
    config: dict[str, Any] = Field(default_factory=dict)
    #: Explicit thread_id override (already rendered if it was a Jinja template).
    thread_id: str | None = None
    #: Workflow-level pin: only this source's key is used when composing.
    primary_source: str | None = None


def build_checkpoint_spec(
    *,
    project: CheckpointConfig | None = None,
    agent: CheckpointConfig | None = None,
    env_backend: str | None = None,
    env_sqlite_path: str | None = None,
    env_bedrock_memory_id: str | None = None,
    env_bedrock_actor_id: str | None = None,
    env_bedrock_region: str | None = None,
    cli_backend: str | None = None,
    cli_thread_id: str | None = None,
    ephemeral: bool = False,
    default_backend: str = "memory",
) -> CheckpointSpec:
    """Merge all configuration layers into a single :class:`CheckpointSpec`.

    Precedence (highest wins): CLI → ENV → entry agent frontmatter → ``abt.yaml`` → *default_backend*.
    Callers with a manifest use :func:`abt.artifacts.run_config.resolve_checkpoint_spec`.
    """
    merged_backend = default_backend
    merged_config: dict[str, Any] = {}
    merged_thread_id: str | None = None
    merged_primary_source: str | None = None

    for layer in (project, agent):
        if layer is None:
            continue
        if layer.backend:
            merged_backend = layer.backend
        merged_config = {**merged_config, **layer.config}
        if layer.thread_id:
            merged_thread_id = layer.thread_id
        if layer.primary_source:
            merged_primary_source = layer.primary_source

    # Layer 3: ENV vars (override workflow + project)
    env_backend_clean = str(env_backend or "").strip()
    if env_backend_clean:
        merged_backend = env_backend_clean

    # Inject env-sourced backend config values.
    # ENV is higher priority than workflow YAML, so use direct assignment (not setdefault).
    if env_sqlite_path:
        merged_config["path"] = env_sqlite_path
    if env_bedrock_memory_id:
        merged_config["memory_id"] = env_bedrock_memory_id
    if env_bedrock_actor_id:
        merged_config["actor_id"] = env_bedrock_actor_id
    if env_bedrock_region:
        merged_config["region_name"] = env_bedrock_region

    # Layer 4: CLI flags (highest priority)
    if ephemeral:
        merged_backend = "memory"
    elif cli_backend:
        merged_backend = str(cli_backend).strip()

    if cli_thread_id:
        merged_thread_id = str(cli_thread_id).strip() or merged_thread_id

    return CheckpointSpec(
        backend=merged_backend,
        config=merged_config,
        thread_id=merged_thread_id or None,
        primary_source=merged_primary_source,
    )


def resolve_checkpoint_layers(
    *,
    project: CheckpointConfig | None,
    agent: CheckpointConfig | None,
    cli_backend: str | None = None,
    cli_thread_id: str | None = None,
    ephemeral: bool = False,
    default_backend: str = "memory",
) -> CheckpointSpec:
    """:func:`build_checkpoint_spec` with the ``ABT_CHECKPOINT_*`` env layer read from Settings.

    Pre-compile callers (no manifest yet) use this directly; everything else goes through
    :func:`abt.artifacts.run_config.resolve_checkpoint_spec`.
    """
    from abt.infra.config.settings import get_settings

    settings = get_settings()
    return build_checkpoint_spec(
        project=project,
        agent=agent,
        env_backend=settings.checkpoint_backend,
        env_sqlite_path=settings.checkpoint_sqlite_path,
        env_bedrock_memory_id=settings.checkpoint_bedrock_memory_id,
        env_bedrock_actor_id=settings.checkpoint_bedrock_actor_id,
        env_bedrock_region=settings.checkpoint_bedrock_region,
        cli_backend=cli_backend,
        cli_thread_id=cli_thread_id,
        ephemeral=ephemeral,
        default_backend=default_backend,
    )


__all__ = ["CheckpointConfig", "CheckpointSpec", "build_checkpoint_spec", "resolve_checkpoint_layers"]
