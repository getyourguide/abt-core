"""Unit tests for the execute / checkpoint.is_first_turn() Jinja globals."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.checkpoint.execute_context import (
    CheckpointNamespace,
    peek_thread_has_checkpoint,
    resolve_checkpoint_execute_context,
)
from abt.checkpoint.spec import CheckpointConfig, build_checkpoint_spec


def test_checkpoint_namespace_is_first_turn():
    ns = CheckpointNamespace(is_first_turn=True)
    assert ns.is_first_turn() is True
    assert ns.exists() is False


def test_checkpoint_namespace_not_first_turn():
    ns = CheckpointNamespace(is_first_turn=False)
    assert ns.is_first_turn() is False
    assert ns.exists() is True


def test_not_executing_returns_execute_false_and_first_turn_default():
    ctx = resolve_checkpoint_execute_context(
        execute=False,
        project_checkpoint=None,
        workspace_dir=None,
        agent_name="my-agent",
    )
    assert ctx.execute is False
    assert ctx.checkpoint.is_first_turn() is True


def test_memory_backend_always_first_turn(tmp_path: Path):
    ctx = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=CheckpointConfig(backend="memory"),
        workspace_dir=tmp_path,
        agent_name="my-agent",
    )
    assert ctx.execute is True
    assert ctx.checkpoint.is_first_turn() is True


def test_unresolvable_thread_id_degrades_to_first_turn(tmp_path: Path):
    # sqlite (persistent backend) with no explicit thread_id and no agent_name
    # fallback available -> resolve_thread_id raises -> degrades gracefully.
    ctx = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=None,
        workspace_dir=tmp_path,
        agent_name=None,
        checkpoint_backend="sqlite",
    )
    assert ctx.execute is True
    assert ctx.checkpoint.is_first_turn() is True


@pytest.mark.anyio
async def test_peek_thread_has_checkpoint_false_when_no_state(tmp_path: Path):
    spec = build_checkpoint_spec(cli_backend="sqlite", env_sqlite_path=str(tmp_path / "cp.sqlite"))
    has_state = await peek_thread_has_checkpoint(spec, workspace_dir=tmp_path, thread_id="fresh-thread")
    assert has_state is False


@pytest.mark.anyio
async def test_peek_thread_has_checkpoint_true_after_saving_state(tmp_path: Path):
    spec = build_checkpoint_spec(cli_backend="sqlite", env_sqlite_path=str(tmp_path / "cp.sqlite"))
    from abt.checkpoint.registry import get_backend

    backend = get_backend(spec.backend)
    config = {"configurable": {"thread_id": "seen-thread", "checkpoint_ns": ""}}
    async with backend.build(spec_config=spec.config, workspace_dir=tmp_path) as saver:
        from langgraph.checkpoint.base import empty_checkpoint

        await saver.aput(config, empty_checkpoint(), {}, {})

    has_state = await peek_thread_has_checkpoint(spec, workspace_dir=tmp_path, thread_id="seen-thread")
    assert has_state is True

    still_fresh = await peek_thread_has_checkpoint(spec, workspace_dir=tmp_path, thread_id="other-thread")
    assert still_fresh is False


def test_peek_failure_degrades_to_first_turn_and_logs_error(tmp_path: Path, monkeypatch, caplog):
    """A backend error during the pre-compile peek (e.g. a misconfigured path or a
    transient I/O error) must not raise — it degrades to is_first_turn=True — and must
    be logged at ERROR (not WARNING) since console output is ERROR-only by default."""
    import abt.checkpoint.execute_context as execute_context

    def _boom(*_args, **_kwargs):
        raise RuntimeError("backend unavailable")

    monkeypatch.setattr(execute_context, "peek_thread_has_checkpoint", _boom)

    with caplog.at_level("ERROR"):
        ctx = resolve_checkpoint_execute_context(
            execute=True,
            project_checkpoint=None,
            workspace_dir=tmp_path,
            agent_name="my-agent",
            checkpoint_backend="sqlite",
            checkpoint_thread_id="thread-a",
        )

    assert ctx.execute is True
    assert ctx.checkpoint.is_first_turn() is True
    assert any(r.levelname == "ERROR" and "pre-compile existence peek failed" in r.message for r in caplog.records)


def test_sqlite_thread_id_resolves_to_first_turn_before_any_state(tmp_path: Path):
    ctx = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=None,
        workspace_dir=tmp_path,
        agent_name="my-agent",
        checkpoint_backend="sqlite",
        checkpoint_thread_id="thread-a",
    )
    assert ctx.execute is True
    assert ctx.checkpoint.is_first_turn() is True


def _write_two_node_workflow(tmp_path: Path):
    """``workflow:mc`` = source ``slack_thread`` -> agent ``analyst`` -> agent ``formatter``."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "mc.yaml").write_text("steps: [slack_thread, analyst, formatter]\n", encoding="utf-8")
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "slack_thread.yaml").write_text("name: slack_thread\ntype: slack\n", encoding="utf-8")

    from abt.project import ProjectContext

    return ProjectContext.from_root(tmp_path)


def _write_conditional_branch_workflow(tmp_path: Path):
    """``workflow:mc`` = source ``alert`` -> conditional -> agent ``agent_a`` (declared first)
    or agent ``agent_b`` (the ``default:`` branch, declared second)."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "mc.yaml").write_text(
        "edges:\n"
        "  - [START, alert]\n"
        "  - from: alert\n"
        "    conditions:\n"
        "      - {field: kind, op: eq, value: a, to: agent_a}\n"
        "    default: agent_b\n"
        "  - [agent_a, END]\n"
        "  - [agent_b, END]\n",
        encoding="utf-8",
    )
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "alert.yaml").write_text("name: alert\ntype: static_text\n", encoding="utf-8")

    from abt.project import ProjectContext

    return ProjectContext.from_root(tmp_path)


async def _put_empty_checkpoint(*, backend_name: str, spec_config, workspace_dir: Path, thread_id: str) -> None:
    from langgraph.checkpoint.base import empty_checkpoint

    from abt.checkpoint.registry import get_backend

    backend = get_backend(backend_name)
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    async with backend.build(spec_config=spec_config, workspace_dir=workspace_dir) as saver:
        await saver.aput(config, empty_checkpoint(), {}, {})


def test_workflow_dispatch_peeks_entry_agent_node_not_bare_thread_id(tmp_path: Path):
    """Regression for a bug found while building on top of this feature: a workflow node
    never writes its checkpoint under the workflow's bare thread_id (each node keeps its
    own conversation at ``{thread_id}::{node}``, see
    ``abt.core.orchestrator.workflow_executor.execute``). Peeking the bare thread_id for a
    ``workflow:<name>`` compile selector must therefore find the *entry agent node's* own
    state (``analyst``, not the source node ``slack_thread``) — otherwise
    ``checkpoint.is_first_turn()`` would report "first turn" forever, no matter how many
    turns actually ran.
    """
    project_ctx = _write_two_node_workflow(tmp_path)
    thread_id = "slack:C1:1.1"

    ctx = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=None,
        workspace_dir=tmp_path,
        agent_name="workflow:mc",
        checkpoint_backend="sqlite",
        checkpoint_thread_id=thread_id,
        project_ctx=project_ctx,
    )
    assert ctx.checkpoint.is_first_turn() is True

    from abt.checkpoint.spec import build_checkpoint_spec

    spec = build_checkpoint_spec(cli_backend="sqlite", cli_thread_id=thread_id)
    import asyncio

    asyncio.run(
        _put_empty_checkpoint(
            backend_name=spec.backend,
            spec_config=spec.config,
            workspace_dir=tmp_path,
            thread_id=f"{thread_id}::analyst",
        )
    )

    # The bare thread_id genuinely has no state — this is the identity a workflow dispatch
    # never writes to, and exactly what made the pre-fix peek always report "first turn".
    still_bare_is_empty = asyncio.run(peek_thread_has_checkpoint(spec, workspace_dir=tmp_path, thread_id=thread_id))
    assert still_bare_is_empty is False

    ctx_again = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=None,
        workspace_dir=tmp_path,
        agent_name="workflow:mc",
        checkpoint_backend="sqlite",
        checkpoint_thread_id=thread_id,
        project_ctx=project_ctx,
    )
    assert ctx_again.checkpoint.is_first_turn() is False


def test_workflow_dispatch_finds_state_on_a_non_entry_conditional_branch(tmp_path: Path):
    """Regression for a review comment on this same fix: the workflow's *entry* agent node
    (first in declaration order) is not necessarily the node that actually runs on a given
    dispatch — a conditional edge can route a thread through a sibling branch instead
    (``agent_a`` is declared first here, but the ``default:`` branch ``agent_b`` is the one
    with real accumulated state). Peeking only the entry node would still report "first turn"
    for a thread that has genuine history under the other branch; every agent node must be
    checked instead.
    """
    project_ctx = _write_conditional_branch_workflow(tmp_path)
    thread_id = "slack:C1:1.1"

    from abt.checkpoint.spec import build_checkpoint_spec

    spec = build_checkpoint_spec(cli_backend="sqlite", cli_thread_id=thread_id)
    import asyncio

    # Only the non-entry branch (agent_b) has state -- as if a prior dispatch of this same
    # thread took the `default:` path.
    asyncio.run(
        _put_empty_checkpoint(
            backend_name=spec.backend,
            spec_config=spec.config,
            workspace_dir=tmp_path,
            thread_id=f"{thread_id}::agent_b",
        )
    )

    ctx = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=None,
        workspace_dir=tmp_path,
        agent_name="workflow:mc",
        checkpoint_backend="sqlite",
        checkpoint_thread_id=thread_id,
        project_ctx=project_ctx,
    )
    assert ctx.checkpoint.is_first_turn() is False


def test_non_workflow_selector_still_peeks_bare_thread_id(tmp_path: Path):
    """A bare agent name (no ``workflow:`` sigil) must keep peeking the bare thread_id —
    the workflow-aware lookup only kicks in for an explicit ``workflow:<name>`` selector."""
    project_ctx = _write_two_node_workflow(tmp_path)
    thread_id = "slack:C1:1.1"
    spec_backend = "sqlite"

    from abt.checkpoint.spec import build_checkpoint_spec

    spec = build_checkpoint_spec(cli_backend=spec_backend, cli_thread_id=thread_id)
    import asyncio

    asyncio.run(
        _put_empty_checkpoint(
            backend_name=spec.backend, spec_config=spec.config, workspace_dir=tmp_path, thread_id=thread_id
        )
    )

    ctx = resolve_checkpoint_execute_context(
        execute=True,
        project_checkpoint=None,
        workspace_dir=tmp_path,
        agent_name="analyst",
        checkpoint_backend=spec_backend,
        checkpoint_thread_id=thread_id,
        project_ctx=project_ctx,
    )
    assert ctx.checkpoint.is_first_turn() is False
