"""``execute`` / ``checkpoint.is_first_turn()`` Jinja globals — dbt's ``execute`` / ``is_incremental()``.

dbt renders a model's SQL exactly once per real invocation, with ``execute`` bound to whether
this is a real run (vs. a parse-only pass) and ``is_incremental()`` answering whether the target
table already exists. abt's analog: ``execute`` is true for ``abt run``/``abt dispatch`` (an
agent is actually about to be invoked), false for compile-only commands (``abt compile``/``build``/
``test``/``doctor``); ``checkpoint.is_first_turn()`` answers whether the resolved thread already
has saved state.

Resolved once, before compile, from whatever's available pre-compile (CLI/env/project-level
checkpoint config). An agent's own ``checkpoint:`` frontmatter thread_id is not consulted here —
that would require the discovery phase to have already run — so it degrades gracefully (treats
the turn as "first") whenever the thread_id can't be determined this early. In practice this
still covers the common case: ``abt watch`` resolves a Slack thread's id and passes it to
``abt dispatch`` as an explicit ``--thread-id``, which *is* visible pre-compile.

For a workflow dispatch, the peek checks every *agent*-kind node's own checkpoint identity
(``{thread_id}::{node}``), not the workflow's bare thread_id — a workflow node never writes
state under the bare thread_id (see :mod:`abt.core.orchestrator.workflow_executor.execute`),
so peeking it would report "first turn" forever regardless of how many turns actually ran.
Every agent node is checked (not just the first in declaration order) because a conditional
edge can route a thread through a different agent on a later dispatch than the one it took
originally — peeking only one node would then wrongly report "first turn" for a thread that
has real history under a sibling branch's node. See :func:`_workflow_checkpoint_node_suffixes`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from abt.checkpoint.registry import get_backend
from abt.checkpoint.spec import CheckpointConfig, CheckpointSpec, resolve_checkpoint_layers
from abt.checkpoint.thread_id import CheckpointConfigError, resolve_thread_id
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.project import ProjectContext

logger = get_logger(__name__)


class CheckpointNamespace:
    """``checkpoint`` object exposed to Jinja: ``{{ checkpoint.is_first_turn() }}``."""

    def __init__(self, *, is_first_turn: bool) -> None:
        self._is_first_turn = is_first_turn

    def is_first_turn(self) -> bool:
        """True when the resolved thread has no prior saved checkpoint state."""
        return self._is_first_turn

    def exists(self) -> bool:
        """True when the resolved thread already has prior saved checkpoint state."""
        return not self._is_first_turn


@dataclass(frozen=True, slots=True)
class CheckpointExecuteContext:
    """Values behind the ``execute`` / ``checkpoint`` Jinja globals for one compile."""

    execute: bool
    checkpoint: CheckpointNamespace


_NOT_EXECUTING = CheckpointExecuteContext(execute=False, checkpoint=CheckpointNamespace(is_first_turn=True))


async def peek_thread_has_checkpoint(spec: CheckpointSpec, *, workspace_dir: Path | None, thread_id: str) -> bool:
    """True if *thread_id* already has saved state in *spec*'s backend.

    Mirrors the ``configurable`` identity a real run would use (see
    :mod:`abt.core.orchestrator.head_execution`): the thread_id is normalized via the
    backend's ``normalize_thread_id`` (if it defines one) and backend-specific
    configurable extras (e.g. Bedrock AgentCore's ``actor_id``) are merged in — otherwise
    the peek would check a different identity than the one the real run reads/writes.
    """
    backend = get_backend(spec.backend)
    normalizer = getattr(backend, "normalize_thread_id", None)
    normalized_thread_id = normalizer(thread_id) if normalizer is not None else thread_id
    configurable = {"thread_id": normalized_thread_id, **backend.extra_configurable(spec.config)}
    async with backend.build(spec_config=spec.config, workspace_dir=workspace_dir) as saver:
        existing = await saver.aget_tuple({"configurable": configurable})
        return existing is not None


async def _any_thread_has_checkpoint(
    spec: CheckpointSpec, *, workspace_dir: Path | None, thread_ids: tuple[str, ...]
) -> bool:
    """True if any of *thread_ids* already has saved state — short-circuits on the first hit."""
    for thread_id in thread_ids:
        if await peek_thread_has_checkpoint(spec, workspace_dir=workspace_dir, thread_id=thread_id):
            return True
    return False


def _workflow_checkpoint_node_suffixes(
    compile_selector: str | None, project_ctx: ProjectContext | None
) -> tuple[str, ...] | None:
    """Return every *agent*-kind node name to peek when *compile_selector* names a workflow.

    A workflow node never writes its checkpoint under the workflow's own bare thread_id —
    each node keeps its own conversation at ``{thread_id}::{node}`` (see
    :mod:`abt.core.orchestrator.workflow_executor.execute`), and only *agent*-kind nodes get a
    checkpoint identity at all (source/prompt/exposure nodes never do). Peeking the bare
    thread_id for a workflow dispatch therefore never finds anything, and
    ``checkpoint.is_first_turn()`` would report "first turn" on every single turn.

    Every agent node is returned — not just the workflow's declared *entry* node
    (:func:`abt.workflows.resolve_workflow_entry_node`, which the confirmation gate keys off
    of) — because a conditional edge can route a thread through a different agent node on a
    later dispatch than the one it originally took: peeking only the entry node would then
    still report "first turn" for a thread that has real accumulated state under a sibling
    branch's node. The caller peeks ``{thread_id}::{node}`` for each and treats the thread as
    having prior state if *any* of them do.

    Returns ``None`` (not an empty tuple) when *compile_selector* isn't a workflow selector, or
    when the workflow has no agent node at all — either way the caller falls back to peeking
    the bare thread_id, today's pre-fix behavior.

    Best-effort only: this re-runs (cheap, offline, no MCP/credential resolution) structural
    discovery of the workflow plus its sources/prompts/exposures — the same "cheap structural
    parse" :func:`abt.artifacts.compile_workflow.required_scope.compute_required_scope_for_selector`
    already tolerates running twice per bootstrap. Any failure here (bad YAML, unknown
    workflow, or a code bug in this lookup itself) falls back to ``None`` rather than breaking
    compile over a Jinja-global nicety — logged at ERROR since a bug here silently produces a
    wrong-branch render exactly like the peek itself failing (see the ``except`` block below
    ``resolve_checkpoint_execute_context``'s own peek call).
    """
    if not compile_selector or project_ctx is None:
        return None

    from abt.selector import split_workflow_selector

    try:
        workflow_name = split_workflow_selector(compile_selector)
    except ValueError:
        return None
    if workflow_name is None:
        return None

    try:
        from abt.artifacts.prompts import discover_prompt_markdown_files
        from abt.exposures import discover_exposures
        from abt.sources import discover_sources
        from abt.workflows import discover_workflows_dir, resolve_workflow_node_kinds

        root = project_ctx.project_root
        project_name = root.name
        workflows = discover_workflows_dir(project_ctx.workflows_dir, project_root=root, project_name=project_name)
        workflow = workflows.get(workflow_name)
        if workflow is None:
            return None

        known_sources = set(discover_sources(project_ctx.sources_dir, project_name=project_name, project_root=root))
        known_prompts = set(
            discover_prompt_markdown_files(project_ctx.prompts_dir, project_name=project_name, project_root=root)
        )
        known_exposures = set(
            discover_exposures(project_ctx.exposures_dir, project_name=project_name, project_root=root)
        )

        node_kinds = resolve_workflow_node_kinds(
            workflow,
            known_agents=set(),
            known_sources=known_sources,
            known_prompts=known_prompts,
            known_exposures=known_exposures,
        )
        agent_nodes = tuple(n for n, kind in node_kinds.items() if kind == "agent")
        return agent_nodes or None
    except Exception:
        logger.error(
            "[checkpoint] workflow agent-node lookup failed for %r; peeking bare thread_id instead",
            compile_selector,
            exc_info=True,
        )
        return None


def resolve_checkpoint_execute_context(
    *,
    execute: bool,
    project_checkpoint: CheckpointConfig | None,
    workspace_dir: Path | None,
    agent_name: str | None,
    checkpoint_backend: str | None = None,
    checkpoint_thread_id: str | None = None,
    checkpoint_ephemeral: bool = False,
    project_ctx: ProjectContext | None = None,
) -> CheckpointExecuteContext:
    """Resolve ``execute``/``checkpoint.is_first_turn()`` before compile starts.

    Only CLI/env/project-level checkpoint config is consulted (agent-frontmatter
    ``checkpoint:`` isn't known until after discovery) — see module docstring.

    *project_ctx*, when given, lets a workflow compile selector (``workflow:<name>``) resolve
    its agent nodes so the peek checks each node's own checkpoint identity instead of the
    workflow's bare (never-written) thread_id — see module docstring and
    :func:`_workflow_checkpoint_node_suffixes`. ``None`` (the default) preserves the original
    bare-thread_id peek, correct for a non-workflow ``abt run``/``abt dispatch``.
    """
    if not execute:
        return _NOT_EXECUTING

    spec = resolve_checkpoint_layers(
        project=project_checkpoint,
        agent=None,
        cli_backend=checkpoint_backend,
        cli_thread_id=checkpoint_thread_id,
        ephemeral=checkpoint_ephemeral,
    )

    if spec.backend == "memory":
        # Ephemeral: every run is a fresh thread regardless of what we'd peek — skip
        # resolving a thread_id (and, for a workflow dispatch, the agent-node lookup
        # in _workflow_checkpoint_node_suffixes) entirely; moot either way since the
        # memory backend never reaches the thread_id it would produce.
        return CheckpointExecuteContext(execute=True, checkpoint=CheckpointNamespace(is_first_turn=True))

    try:
        thread_id = resolve_thread_id(
            explicit=spec.thread_id,
            source_keys=[],
            agent_name=agent_name or "default",
            backend=spec.backend,
        )
    except CheckpointConfigError:
        logger.debug("[checkpoint] thread_id not resolvable pre-compile; checkpoint.is_first_turn() defaults True")
        return CheckpointExecuteContext(execute=True, checkpoint=CheckpointNamespace(is_first_turn=True))

    peek_thread_ids = (thread_id,)
    node_suffixes = _workflow_checkpoint_node_suffixes(agent_name, project_ctx)
    if node_suffixes:
        peek_thread_ids = tuple(f"{thread_id}::{node}" for node in node_suffixes)

    try:
        has_state = asyncio.run(
            _any_thread_has_checkpoint(spec, workspace_dir=workspace_dir, thread_ids=peek_thread_ids)
        )
    except Exception:
        # ERROR (not WARNING): console logging keeps WARNING/INFO in the log file only
        # (see configure_cli_logging) — a silently-wrong-branch render needs to be
        # visible by default, not buried in <workspace>/logs/abt.log.
        logger.error(
            "[checkpoint] pre-compile existence peek failed; checkpoint.is_first_turn() defaults True",
            exc_info=True,
        )
        return CheckpointExecuteContext(execute=True, checkpoint=CheckpointNamespace(is_first_turn=True))

    return CheckpointExecuteContext(execute=True, checkpoint=CheckpointNamespace(is_first_turn=not has_state))


__all__ = [
    "CheckpointExecuteContext",
    "CheckpointNamespace",
    "peek_thread_has_checkpoint",
    "resolve_checkpoint_execute_context",
]
