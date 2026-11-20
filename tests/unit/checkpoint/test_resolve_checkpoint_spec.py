"""``resolve_checkpoint_spec``: the one checkpoint resolver every run path uses."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts.models import AgentResource, CompiledProjectConfig, ManifestMetadata, WritableManifest
from abt.artifacts.run_config import resolve_checkpoint_spec
from abt.checkpoint import CheckpointConfig
from abt.infra.config.settings import reset_settings
from abt.workflows import WorkflowResource, desugar_steps


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    for name in ("ABT_CHECKPOINT_BACKEND", "ABT_CHECKPOINT_SQLITE_PATH"):
        monkeypatch.delenv(name, raising=False)
    reset_settings()
    yield
    reset_settings()


def _agent(name: str, checkpoint: CheckpointConfig | None = None, approvals: dict | None = None) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.proj.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="You are helpful.",
        checkpoint=checkpoint,
        approvals=approvals,
    )


def _manifest(
    *,
    project: CheckpointConfig | None = None,
    agents: list[AgentResource],
    workflows: dict[str, list[str]] | None = None,
    approvals: dict | None = None,
) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0", generated_at="2026-01-01T00:00:00+00:00", invocation_id="i", project_name="proj"
        ),
        agents={a.name: a for a in agents},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        workflows={
            name: WorkflowResource(
                unique_id=f"workflow.proj.{name}",
                name=name,
                edges=tuple(desugar_steps(steps, workflow_name=name)),
                source_path="workflows/flow.yaml",
            )
            for name, steps in (workflows or {}).items()
        },
        project_config=CompiledProjectConfig(checkpoint=project, approvals=approvals),
    )


def test_project_checkpoint_is_lowest_layer() -> None:
    m = _manifest(project=CheckpointConfig(backend="sqlite", config={"path": "/p.db"}), agents=[_agent("a")])
    spec = resolve_checkpoint_spec(m, "a", kind="agent")
    assert (spec.backend, spec.config) == ("sqlite", {"path": "/p.db"})


def test_entry_agent_checkpoint_overrides_project() -> None:
    m = _manifest(
        project=CheckpointConfig(backend="sqlite", config={"path": "/p.db"}),
        agents=[_agent("a", CheckpointConfig(backend="dynamodb", config={"table_name": "t"}))],
    )
    spec = resolve_checkpoint_spec(m, "a", kind="agent")
    assert spec.backend == "dynamodb"
    assert spec.config == {"path": "/p.db", "table_name": "t"}


def test_env_overrides_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_CHECKPOINT_BACKEND", "sqlite")
    reset_settings()
    m = _manifest(agents=[_agent("a", CheckpointConfig(backend="dynamodb"))])
    assert resolve_checkpoint_spec(m, "a", kind="agent").backend == "sqlite"


def test_cli_overrides_env_and_ephemeral_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_CHECKPOINT_BACKEND", "sqlite")
    reset_settings()
    m = _manifest(agents=[_agent("a", CheckpointConfig(backend="dynamodb", thread_id="t1"))])
    spec = resolve_checkpoint_spec(m, "a", kind="agent", cli_backend="postgres", cli_thread_id="t2")
    assert (spec.backend, spec.thread_id) == ("postgres", "t2")
    assert resolve_checkpoint_spec(m, "a", kind="agent", cli_backend="postgres", ephemeral=True).backend == "memory"


def test_workflow_uses_its_entry_agent_node_checkpoint() -> None:
    """A workflow's checkpoint comes from its first *agent* node, not just abt.yaml."""
    m = _manifest(
        agents=[_agent("triage", CheckpointConfig(backend="dynamodb")), _agent("writer")],
        workflows={"flow": ["triage", "writer"]},
    )
    assert resolve_checkpoint_spec(m, "flow", kind="workflow").backend == "dynamodb"


def test_dependency_checkpoint_never_consulted() -> None:
    m = _manifest(
        agents=[_agent("triage"), _agent("writer", CheckpointConfig(backend="dynamodb"))],
        workflows={"flow": ["triage", "writer"]},
    )
    assert resolve_checkpoint_spec(m, "flow", kind="workflow").backend == "memory"


def test_stateless_guard_and_workflow_run_agree(tmp_path: Path) -> None:
    """Failure mode: entry node declares dynamodb, ``--stateless`` workflow dispatch.

    The guard must accept (dynamodb survives) because the workflow run itself uses dynamodb —
    both read the same resolver, so they can't disagree.
    """
    from abt.commands.stateless_guard import assert_stateless_compatible_dispatch

    root = tmp_path / "proj"
    root.mkdir()
    m = _manifest(
        agents=[_agent("triage", CheckpointConfig(backend="dynamodb"), approvals={"use": "slack"}), _agent("w")],
        workflows={"flow": ["triage", "w"]},
        approvals={"enabled": True, "store": {"backend": "dynamodb"}},
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert resolve_checkpoint_spec(m, "flow", kind="workflow").backend == "dynamodb"
    assert_stateless_compatible_dispatch(m, "flow", root, kind="workflow", workspace=scratch)


def test_name_collision_kind_decides_agent_vs_workflow_entry() -> None:
    """An agent and a workflow may share a name: ``abt run`` resolves the agent, ``abt dispatch``
    the workflow's entry node — never one silently standing in for the other."""
    m = _manifest(
        agents=[
            _agent("flow", CheckpointConfig(backend="sqlite", config={"path": "/a.db"})),
            _agent("triage", CheckpointConfig(backend="dynamodb")),
        ],
        workflows={"flow": ["triage", "flow"]},
    )
    assert resolve_checkpoint_spec(m, "flow", kind="agent").backend == "sqlite"
    assert resolve_checkpoint_spec(m, "flow", kind="workflow").backend == "dynamodb"


def test_workflow_entry_matches_the_confirmation_gate_entry_node() -> None:
    from abt.artifacts.run_config import resolve_entry_agent
    from abt.core.orchestrator.workflow_executor.graph import workflow_node_names
    from abt.workflows import resolve_workflow_entry_node, resolve_workflow_node_kinds

    m = _manifest(agents=[_agent("triage"), _agent("writer")], workflows={"flow": ["triage", "writer"]})
    workflow = m.workflows["flow"]
    kinds = resolve_workflow_node_kinds(workflow, known_agents=set(m.agents))
    gate_entry = resolve_workflow_entry_node(workflow_node_names(workflow), kinds)
    entry = resolve_entry_agent(m, "flow", kind="workflow")
    assert entry is not None and entry.name == gate_entry == "triage"
