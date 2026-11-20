"""Resume-only agent builder (checkpoint attached, no new prompt)."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from abt.checkpoint import CheckpointSpec, resolve_thread_id
from abt.checkpoint.thread_id import CheckpointConfigError
from abt.infra.io.workspace import workspace_dir_from_run_results_dir
from abt.runtime import AgentConfig


@asynccontextmanager
async def build_agent_for_resume(
    config: AgentConfig,
    *,
    run_results_dir: Path,
    checkpoint_spec: CheckpointSpec,
    thread_id: str | None = None,
    source_thread_keys: list[str] | None = None,
) -> AsyncGenerator[tuple[Any, str, dict[str, Any]], None]:
    """Async context manager for resume-only use.

    Yields ``(compiled_agent, run_thread_id, backend_extras)``:

    - ``compiled_agent`` — a LangGraph agent with the checkpoint backend
      attached so callers can call ``agent.aget_state(...)`` and
      ``agent.astream(Command(resume=...))`` without running a new prompt.
    - ``run_thread_id`` — the (normalised) thread id to put under
      ``configurable.thread_id``.
    - ``backend_extras`` — extra ``configurable`` keys the backend needs.
      Bedrock AgentCore requires ``actor_id``; SQLite/memory return ``{}``.
      Callers MUST merge these into every ``aget_state`` /
      ``astream(Command(resume=...))`` config or those calls will fail at
      runtime (e.g. ``"RunnableConfig must contain 'actor_id' for AgentCore
      Checkpointer"``).

    The backend is torn down on context exit.

    Intended for :func:`~abt.infra.approvals.resume.run_resume_phase`.
    """
    import abt.core.orchestrator as orchestrator_pkg

    spec = checkpoint_spec
    try:
        run_thread_id = resolve_thread_id(
            explicit=thread_id or spec.thread_id,
            source_keys=source_thread_keys or [],
            agent_name=config.name,
            backend=spec.backend,
        )
    except CheckpointConfigError as exc:
        raise ValueError(str(exc)) from exc

    backend = orchestrator_pkg.get_backend(spec.backend)
    normalizer = getattr(backend, "normalize_thread_id", None)
    if normalizer is not None:
        run_thread_id = normalizer(run_thread_id)

    backend_extras: dict[str, Any] = backend.extra_configurable(spec.config) or {}

    workspace_dir = workspace_dir_from_run_results_dir(run_results_dir)
    async with backend.build(spec_config=spec.config, workspace_dir=workspace_dir) as saver:
        agent = orchestrator_pkg.create_agent_from_config(config, run_results_dir=run_results_dir, checkpointer=saver)
        yield agent, run_thread_id, backend_extras
