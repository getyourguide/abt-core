"""Run-time views derived from the compiled manifest (the only place run config comes from)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from abt.checkpoint.spec import CheckpointSpec, resolve_checkpoint_layers

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource, WritableManifest

#: What a run targets: ``abt run`` runs an agent, ``abt dispatch`` a workflow. Explicit, never
#: guessed from the name — an agent and a workflow may share one.
EntryKind = Literal["agent", "workflow"]


def resolve_entry_agent(manifest: WritableManifest, name: str | None, *, kind: EntryKind) -> AgentResource | None:
    """The agent whose run-config (``checkpoint:``/``approvals:``) governs a run of *name*.

    ``kind="agent"``: the agent *name*. ``kind="workflow"``: the workflow's entry agent node
    (:func:`~abt.workflows.resolve_workflow_entry_node`, the node the confirmation gate keys off
    ). ``None`` when *name* is blank/unknown or the workflow has no agent node.
    """
    if not name:
        return None
    if kind == "agent":
        return manifest.agents.get(name)
    workflow = manifest.workflows.get(name)
    if workflow is None:
        return None
    from abt.core.orchestrator.workflow_executor.graph import workflow_node_names
    from abt.workflows import resolve_workflow_entry_node, resolve_workflow_node_kinds

    node_kinds = resolve_workflow_node_kinds(
        workflow,
        known_agents=set(manifest.agents),
        known_sources=set(manifest.sources),
        known_prompts=set(manifest.prompts),
        known_exposures=set(manifest.exposures),
    )
    entry = resolve_workflow_entry_node(workflow_node_names(workflow), node_kinds)
    return manifest.agents.get(entry) if entry and node_kinds.get(entry) == "agent" else None


def resolve_checkpoint_spec(
    manifest: WritableManifest,
    name: str | None,
    *,
    kind: EntryKind,
    cli_backend: str | None = None,
    cli_thread_id: str | None = None,
    ephemeral: bool = False,
    default_backend: str = "memory",
) -> CheckpointSpec:
    """The one checkpoint spec for running *name*, an agent or a workflow per *kind*.

    Precedence (highest wins): CLI (``--ephemeral`` > ``--checkpoint-backend``/``--thread-id``)
    > ``ABT_CHECKPOINT_*`` env > entry agent's frontmatter ``checkpoint:`` > ``abt.yaml``
    ``config.checkpoint`` > *default_backend* (``memory``; ``abt chat`` passes ``sqlite``). A dependency's own ``checkpoint:`` is never consulted.
    """
    entry = resolve_entry_agent(manifest, name, kind=kind)
    return resolve_checkpoint_layers(
        project=manifest.project_config.checkpoint,
        agent=entry.checkpoint if entry is not None else None,
        cli_backend=cli_backend,
        cli_thread_id=cli_thread_id,
        ephemeral=ephemeral,
        default_backend=default_backend,
    )


__all__ = ["EntryKind", "resolve_checkpoint_spec", "resolve_entry_agent"]
