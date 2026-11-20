"""Unit tests for CheckpointSpec + build_checkpoint_spec precedence merging."""

from __future__ import annotations

from abt.checkpoint.spec import CheckpointConfig, CheckpointSpec, build_checkpoint_spec

# ── Defaults ──────────────────────────────────────────────────────────────────


def test_defaults_to_memory_backend():
    spec = build_checkpoint_spec()
    assert spec.backend == "memory"
    assert spec.config == {}
    assert spec.thread_id is None
    assert spec.primary_source is None


# ── Layer 1: project YAML ─────────────────────────────────────────────────────


def test_project_yaml_sets_backend():
    spec = build_checkpoint_spec(project=CheckpointConfig(**{"backend": "sqlite"}))
    assert spec.backend == "sqlite"


def test_project_yaml_sets_config():
    spec = build_checkpoint_spec(project=CheckpointConfig(**{"backend": "sqlite", "config": {"path": "/tmp/ck.db"}}))
    assert spec.config["path"] == "/tmp/ck.db"


def test_project_yaml_sets_thread_id():
    spec = build_checkpoint_spec(project=CheckpointConfig(**{"thread_id": "stable-thread"}))
    assert spec.thread_id == "stable-thread"


# ── Layer 2: workflow YAML overrides project ──────────────────────────────────


def test_agent_checkpoint_overrides_project_backend():
    spec = build_checkpoint_spec(
        project=CheckpointConfig(**{"backend": "sqlite"}),
        agent=CheckpointConfig(**{"backend": "bedrock_agentcore"}),
    )
    assert spec.backend == "bedrock_agentcore"


def test_agent_checkpoint_merges_config_over_project():
    spec = build_checkpoint_spec(
        project=CheckpointConfig(**{"backend": "sqlite", "config": {"path": "/proj.db", "extra": "keep"}}),
        agent=CheckpointConfig(**{"config": {"path": "/wf.db"}}),
    )
    assert spec.config["path"] == "/wf.db"
    assert spec.config["extra"] == "keep"


def test_agent_checkpoint_sets_primary_source():
    spec = build_checkpoint_spec(
        agent=CheckpointConfig(**{"backend": "sqlite", "primary_source": "slack_thread"}),
    )
    assert spec.primary_source == "slack_thread"


def test_agent_checkpoint_thread_id_overrides_project():
    spec = build_checkpoint_spec(
        project=CheckpointConfig(**{"thread_id": "project-thread"}),
        agent=CheckpointConfig(**{"thread_id": "workflow-thread"}),
    )
    assert spec.thread_id == "workflow-thread"


# ── Layer 3: ENV overrides workflow + project ─────────────────────────────────


def test_env_backend_overrides_workflow():
    spec = build_checkpoint_spec(
        agent=CheckpointConfig(**{"backend": "sqlite"}),
        env_backend="bedrock_agentcore",
    )
    assert spec.backend == "bedrock_agentcore"


def test_env_sqlite_path_overrides_yaml():
    spec = build_checkpoint_spec(
        agent=CheckpointConfig(**{"config": {"path": "/yaml.db"}}),
        env_sqlite_path="/env.db",
    )
    assert spec.config["path"] == "/env.db"


def test_env_bedrock_fields_populate_config():
    spec = build_checkpoint_spec(
        env_bedrock_memory_id="mem-123",
        env_bedrock_actor_id="abt-prod",
        env_bedrock_region="eu-central-1",
    )
    assert spec.config["memory_id"] == "mem-123"
    assert spec.config["actor_id"] == "abt-prod"
    assert spec.config["region_name"] == "eu-central-1"


# ── Layer 4: CLI flags (highest) ──────────────────────────────────────────────


def test_cli_backend_overrides_env():
    spec = build_checkpoint_spec(env_backend="sqlite", cli_backend="memory")
    assert spec.backend == "memory"


def test_cli_thread_id_overrides_yaml():
    spec = build_checkpoint_spec(
        project=CheckpointConfig(**{"thread_id": "project"}),
        agent=CheckpointConfig(**{"thread_id": "workflow"}),
        cli_thread_id="cli-explicit",
    )
    assert spec.thread_id == "cli-explicit"


def test_ephemeral_forces_memory_regardless_of_other_layers():
    spec = build_checkpoint_spec(
        project=CheckpointConfig(**{"backend": "sqlite"}),
        env_backend="bedrock_agentcore",
        cli_backend="sqlite",
        ephemeral=True,
    )
    assert spec.backend == "memory"


def test_ephemeral_takes_priority_over_cli_backend():
    spec = build_checkpoint_spec(cli_backend="sqlite", ephemeral=True)
    assert spec.backend == "memory"


# ── Model validation ──────────────────────────────────────────────────────────


def test_checkpoint_spec_is_frozen():
    spec = CheckpointSpec(backend="memory")
    import pytest
    from pydantic import ValidationError

    with pytest.raises((ValidationError, TypeError, AttributeError)):
        spec.backend = "sqlite"  # type: ignore[misc]


def test_project_yaml_none_is_safe():
    spec = build_checkpoint_spec(project=None, agent=None)
    assert spec.backend == "memory"
