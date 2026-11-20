"""Tests for abt.project.ProjectContext path resolution.

Guards the workspace/run_results_dir contract:
- workspace = configurable base dir where target/ lives
- run_results_dir = workspace / target / run_results  (always)
- AGENT_WORKSPACE_DIR overrides workspace but NOT run_results_dir directly
- apply_env() publishes workspace to AGENT_WORKSPACE_DIR
- No path should contain the target/workspace/run_results nesting
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from abt.commands.clean import clean_project
from abt.commands.flags import read_project_flags
from abt.exceptions import ProjectConfigError
from abt.infra.io.workspace import (
    create_run_dir,
    inflight_run_names,
    register_active_run_dir,
    unregister_active_run_dir,
)
from abt.project import (
    ProjectConfig,
    ProjectContext,
    load_template_vars_from_abt_yaml,
    reset_artifacts_dir,
)

pytestmark = pytest.mark.usefixtures("abt_project_dirs")

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


def test_project_context_defaults(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.project_root == tmp_path.resolve()
    assert ctx.workspace == tmp_path.resolve()
    assert ctx.agents_dir == (tmp_path / "agents").resolve()
    assert ctx.few_shots_dir == (tmp_path / "few_shots").resolve()
    assert ctx.tools_dir == (tmp_path / "tools").resolve()
    assert ctx.contracts_dir == (tmp_path / "contracts").resolve()
    assert ctx.mcps_dir == (tmp_path / "mcps").resolve()
    assert ctx.skills_dirs == [(tmp_path / ".abt" / "skills").resolve()]
    assert ctx.logs_dir == (tmp_path / "logs").resolve()
    assert ctx.run_results_dir == (tmp_path / "target" / "run_results").resolve()


def test_project_context_workspace_defaults_to_project_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.workspace == ctx.project_root


# ---------------------------------------------------------------------------
# AGENT_WORKSPACE_DIR override
# ---------------------------------------------------------------------------


def test_project_context_honors_workspace_env_override(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "custom_workspace"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(override))
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.workspace == override.resolve()
    assert ctx.logs_dir == (override / "logs").resolve()
    assert ctx.run_results_dir == (override / "target" / "run_results").resolve()


def test_workspace_override_does_not_change_project_root(tmp_path: Path, monkeypatch) -> None:
    """AGENT_WORKSPACE_DIR must only affect workspace & run_results_dir, not project_root."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "custom"))
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.project_root == tmp_path.resolve()
    assert ctx.workspace != ctx.project_root


def test_workspace_override_does_not_change_agents_dir(tmp_path: Path, monkeypatch) -> None:
    """Agents, tools, etc. should stay relative to project_root, not workspace."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "custom"))
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.agents_dir == (tmp_path / "agents").resolve()
    assert ctx.tools_dir == (tmp_path / "tools").resolve()


# ---------------------------------------------------------------------------
# Path invariants
# ---------------------------------------------------------------------------


def test_run_results_dir_always_under_workspace(tmp_path: Path, monkeypatch) -> None:
    """run_results_dir must be a subdirectory of workspace."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert str(ctx.run_results_dir).startswith(str(ctx.workspace))


def test_run_results_dir_always_under_workspace_with_override(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "alt_workspace"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(override))
    ctx = ProjectContext.from_root(tmp_path)
    assert str(ctx.run_results_dir).startswith(str(ctx.workspace))


def test_run_results_dir_ends_with_target_run_results(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.run_results_dir.parent.name == "target"
    assert ctx.run_results_dir.name == "run_results"


def test_no_old_nested_workspace_segment(tmp_path: Path, monkeypatch) -> None:
    """Regression: no path should contain 'target/workspace/run_results'."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert "target/workspace" not in str(ctx.run_results_dir)


def test_no_old_nested_workspace_segment_with_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "override"))
    ctx = ProjectContext.from_root(tmp_path)
    assert "target/workspace" not in str(ctx.run_results_dir)


def test_all_paths_are_absolute(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.project_root.is_absolute()
    assert ctx.workspace.is_absolute()
    assert ctx.logs_dir.is_absolute()
    assert ctx.run_results_dir.is_absolute()
    assert ctx.agents_dir.is_absolute()
    assert ctx.tools_dir.is_absolute()
    assert all(d.is_absolute() for d in ctx.skills_dirs)


def test_all_paths_are_absolute_with_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "ws"))
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.workspace.is_absolute()
    assert ctx.run_results_dir.is_absolute()


# ---------------------------------------------------------------------------
# apply_env() publishes correct values
# ---------------------------------------------------------------------------


def test_apply_env_publishes_workspace_not_run_results(tmp_path: Path, monkeypatch) -> None:
    """Regression: AGENT_WORKSPACE_DIR must point to workspace, not run_results_dir."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    published = os.environ["AGENT_WORKSPACE_DIR"]
    assert published == str(ctx.workspace)
    assert published != str(ctx.run_results_dir)


def test_apply_env_publishes_workspace_with_override(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "custom_ws"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(override))
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    assert os.environ["AGENT_WORKSPACE_DIR"] == str(override.resolve())


def test_apply_env_sets_project_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    assert os.environ["ABT_PROJECT_ROOT"] == str(tmp_path.resolve())


def test_apply_env_sets_mcps_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    assert os.environ["ABT_MCPS_DIR"] == str(ctx.mcps_dir)


# ---------------------------------------------------------------------------
# Consistency: workspace + run_results_dir derivation
# ---------------------------------------------------------------------------


def test_run_results_is_derived_from_workspace(tmp_path: Path, monkeypatch) -> None:
    """run_results_dir must always equal workspace / target / run_results."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.run_results_dir == (ctx.workspace / "target" / "run_results").resolve()
    assert ctx.logs_dir == (ctx.workspace / "logs").resolve()


def test_run_results_is_derived_from_workspace_with_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path / "override"))
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.run_results_dir == (ctx.workspace / "target" / "run_results").resolve()
    assert ctx.logs_dir == (ctx.workspace / "logs").resolve()


# ---------------------------------------------------------------------------
# abt.yaml config loading
# ---------------------------------------------------------------------------


def test_project_context_reads_abt_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: custom_agents\n  few_shots: shared_few_shots\n  tools: custom_tools\n"
    )
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.agents_dir == (tmp_path / "custom_agents").resolve()
    assert ctx.few_shots_dir == (tmp_path / "shared_few_shots").resolve()
    assert ctx.tools_dir == (tmp_path / "custom_tools").resolve()


def test_project_context_mcps_path_override(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("paths:\n  mcps: custom_mcps\n")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.mcps_dir == (tmp_path / "custom_mcps").resolve()


def test_project_context_validate_mcps_path_rejects_file(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("paths:\n  mcps: mcps\n", encoding="utf-8")
    (tmp_path / "mcps").write_text("{}", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    with pytest.raises(ProjectConfigError, match="must be a directory"):
        ctx.validate_mcps_path()


@pytest.mark.parametrize(
    "abt_yaml",
    ["paths:\n  agents: 123\n", "paths:\n  agents:\n", 'paths:\n  agents: "  "\n'],
    ids=["entry-not-a-string", "entry-empty", "entry-blank-string"],
)
def test_project_context_rejects_path_entry_that_is_not_a_string(tmp_path: Path, abt_yaml: str) -> None:
    (tmp_path / "abt.yaml").write_text(abt_yaml, encoding="utf-8")
    with pytest.raises(ProjectConfigError, match=r"paths\.agents must be a non-empty path string") as exc:
        ProjectContext.from_root(tmp_path)
    assert exc.value.code == "E_INVALID_ABT_YAML"


@pytest.mark.parametrize("unused_entry", ["docs:\n", "custom: []\n"], ids=["empty", "non-string"])
def test_project_context_ignores_unused_paths_key(tmp_path: Path, unused_entry: str) -> None:
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  " + unused_entry, encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.agents_dir == (tmp_path / "agents").resolve()


def test_read_project_flags_strict_tools_from_abt_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("flags:\n  strict_tools: true\n")
    assert read_project_flags(tmp_path).strict_tools is True
    (tmp_path / "abt.yaml").write_text("flags:\n  strict_tools: false\n")
    assert read_project_flags(tmp_path).strict_tools is False
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    assert read_project_flags(tmp_path).strict_tools is None


def test_project_config_reads_nested_config_from_abt_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n"
        "  confluence:\n"
        "    space: MOCK\n"
        "  min_offload_chars: 5000\n"
        "  mcp_tool_cache_ttl_seconds: 111\n"
        "  mcp_source_max_concurrency: 3\n"
        "  mcp_get_tools_timeout_seconds: 25\n"
        "  mcp_get_tools_retries: 2\n"
        "  mcp_get_tools_retry_base_ms: 250\n"
        "  package_root: /tmp/pkg\n"
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.confluence_space == "MOCK"
    assert cfg.min_offload_chars == 5000
    assert cfg.mcp_tool_cache_ttl_seconds == 111.0
    assert cfg.mcp_source_max_concurrency == 3
    assert cfg.mcp_get_tools_timeout_seconds == 25.0
    assert cfg.mcp_get_tools_retries == 2
    assert cfg.mcp_get_tools_retry_base_ms == 250
    assert cfg.package_root == "/tmp/pkg"


def test_project_config_reads_subagents_defaults_from_abt_yaml(tmp_path: Path) -> None:
    """Regression test: ``config.subagents`` must be wired through
    ``ProjectConfig.from_abt_yaml``, and the
    key must not trip the "unknown abt.yaml config keys" warning.
    """
    import warnings

    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()
    (tmp_path / "abt.yaml").write_text("config:\n  subagents:\n    defaults:\n      mode: async\n")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cfg = ProjectConfig.from_abt_yaml(tmp_path)

    assert cfg.subagents == {"defaults": {"mode": "async"}}
    assert not any("subagents" in str(w.message) for w in caught)


def test_config_block_renders_var_templates(tmp_path: Path) -> None:
    """``{{ var(...) }}`` renders across the config: block — not just middleware."""
    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()
    (tmp_path / "vars.yaml").write_text(
        "weak_model: bedrock_converse:eu.anthropic.claude-haiku-4-5\n"
        "strong_model: bedrock_converse:eu.anthropic.claude-opus-4-8\n"
    )
    (tmp_path / "abt.yaml").write_text(
        "config:\n"
        "  synthesis_model:\n"
        "    model: \"{{ var('weak_model') }}\"\n"
        "  middleware:\n"
        "    - compaction:\n"
        "        model_id: \"{{ var('strong_model') }}\"\n"
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.synthesis_model == {"model": "bedrock_converse:eu.anthropic.claude-haiku-4-5"}
    assert cfg.middleware == [{"compaction": {"model_id": "bedrock_converse:eu.anthropic.claude-opus-4-8"}}]


def test_config_var_honours_cli_vars(tmp_path: Path) -> None:
    """``--vars`` wins over ``vars.yaml`` in ``config:`` exactly like in prompts."""
    (tmp_path / "vars.yaml").write_text("weak_model: from-vars-yaml\n")
    (tmp_path / "abt.yaml").write_text("config:\n  synthesis_model:\n    model: \"{{ var('weak_model') }}\"\n")
    cfg = ProjectConfig.from_abt_yaml(tmp_path, cli_vars={"weak_model": "from-cli"})
    assert cfg.synthesis_model == {"model": "from-cli"}


def test_scoped_guardrail_resolution_renders_synthesis_model_var(tmp_path: Path) -> None:
    """A scoped guardrail overlay must not clobber the rendered synthesis_model with a raw template.

    The overlay is pulled from raw abt.yaml; before this was rendered, resolving the
    guardrail config for a scoped agent/workflow overwrote the (rendered) base
    ``synthesis_model`` with the unexpanded ``{{ var('weak_model') }}`` — which then
    reached the model factory verbatim on the subagent synthesis path.
    """
    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()
    (tmp_path / "vars.yaml").write_text("weak_model: bedrock_converse:eu.anthropic.claude-haiku-4-5\n")
    (tmp_path / "abt.yaml").write_text(
        "config:\n"
        "  synthesis_model:\n"
        "    model: \"{{ var('weak_model') }}\"\n"
        # a scoped agent block makes the guardrail overlay non-empty, exercising the
        # merge path, which must carry synthesis_model through rendered.
        "agents:\n"
        "  github-investigator:\n"
        "    config:\n"
        "      recursion_limit: 42\n"
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path).for_agent("github-investigator")
    assert cfg.recursion_limit == 42
    assert cfg.synthesis_model == {"model": "bedrock_converse:eu.anthropic.claude-haiku-4-5"}


def test_config_block_missing_var_is_an_error(tmp_path: Path) -> None:
    """A ``var()`` with no value and no default fails compile instead of rendering ``""``."""
    from abt.exceptions import ProjectConfigError

    (tmp_path / "abt.yaml").write_text("config:\n  testing:\n    judge_model_id: \"{{ var('missing') }}\"\n")
    with pytest.raises(ProjectConfigError, match="missing"):
        ProjectConfig.from_abt_yaml(tmp_path)


def test_project_context_tests_dir_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.tests_dir == (tmp_path / "tests").resolve()


def test_project_context_tests_dir_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  tests: eval_suite\n")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.tests_dir == (tmp_path / "eval_suite").resolve()


def test_project_config_judge_defaults_without_testing_section(tmp_path: Path) -> None:
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.judge_model_id is None
    assert cfg.judge_temperature is None


def test_project_config_reads_testing_section(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  testing:\n    judge_model_id: gpt-4o-mini\n    judge_temperature: 0.3\n"
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.judge_model_id == "gpt-4o-mini"
    assert cfg.judge_temperature == 0.3


def test_project_config_invalid_judge_temperature_raises_project_config_error(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  testing:\n    judge_temperature: not-a-float\n",
        encoding="utf-8",
    )
    with pytest.raises(ProjectConfigError, match="judge_temperature|float|valid"):
        ProjectConfig.from_abt_yaml(tmp_path)


def test_project_config_error_hint_links_the_published_configuration_page(tmp_path: Path) -> None:
    # Literal on purpose: a pip install has no docs/ directory, so the hint must point at the published page.
    (tmp_path / "abt.yaml").write_text("config:\n  verbos: true\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError) as exc_info:
        ProjectConfig.from_abt_yaml(tmp_path)
    assert exc_info.value.hint == "See https://getyourguide.github.io/abt-core/reference/configuration/."


def test_reset_artifacts_dir_refuses_symlink_outside_workspace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("keep", encoding="utf-8")
    target = tmp_path / "target"
    target.symlink_to(outside, target_is_directory=True)
    reset_artifacts_dir(tmp_path)
    assert outside_file.is_file()
    assert (tmp_path / "target").is_dir()
    assert not (tmp_path / "target").is_symlink()


def test_reset_artifacts_dir_replaces_non_directory_target(tmp_path: Path) -> None:
    (tmp_path / "target").write_text("not a directory", encoding="utf-8")
    reset_artifacts_dir(tmp_path)
    assert (tmp_path / "target").is_dir()


def test_reset_artifacts_dir_removes_and_recreates(tmp_path: Path) -> None:
    art = tmp_path / "target"
    stale = art / "run_results" / "old.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("x", encoding="utf-8")
    reset_artifacts_dir(tmp_path)
    assert art.is_dir()
    assert not stale.is_file()


def test_reset_artifacts_dir_tolerates_a_concurrent_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    real_rmtree = shutil.rmtree

    def removed_by_another_run(path: Path) -> None:
        real_rmtree(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(shutil, "rmtree", removed_by_another_run)
    reset_artifacts_dir(tmp_path)
    assert (tmp_path / "target").is_dir()


def _make_run(tmp_path: Path, name: str) -> Path:
    run_dir = tmp_path / "target" / "run_results" / name
    run_dir.mkdir(parents=True)
    (run_dir / "run.log").write_text("x", encoding="utf-8")
    return run_dir


def test_reset_artifacts_dir_keeps_a_run_still_in_flight(tmp_path: Path) -> None:
    live = _make_run(tmp_path, "live_i1")
    finished = _make_run(tmp_path, "finished_i1")
    (tmp_path / "target" / "manifest.json").write_text("{}", encoding="utf-8")
    register_active_run_dir(live)
    try:
        reset_artifacts_dir(tmp_path)
        assert (live / "run.log").is_file()
        assert not finished.exists()
        assert not (tmp_path / "target" / "manifest.json").exists()
    finally:
        unregister_active_run_dir(live)


def test_reset_artifacts_dir_wipes_a_run_once_it_is_unregistered(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path, "live_i1")
    register_active_run_dir(run_dir)
    unregister_active_run_dir(run_dir)
    reset_artifacts_dir(tmp_path)
    assert list((tmp_path / "target").iterdir()) == []


def test_reset_artifacts_dir_ignores_a_leaked_marker(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path, "crashed_i1")
    register_active_run_dir(run_dir)
    marker = tmp_path / "target" / ".inflight" / run_dir.name
    stale = time.time() - 25 * 3600
    os.utime(marker, (stale, stale))
    try:
        reset_artifacts_dir(tmp_path)
        assert not run_dir.exists()
    finally:
        unregister_active_run_dir(run_dir)


def _stale(path: Path) -> None:
    old = time.time() - 25 * 3600
    os.utime(path, (old, old))


@pytest.mark.parametrize("with_live_run", [False, True])
def test_reset_artifacts_dir_keeps_a_run_created_after_the_marker_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_live_run: bool
) -> None:
    """A run that starts between the reset reading the markers and deleting must not lose its directory."""
    other = _make_run(tmp_path, "other_i1")
    live = _make_run(tmp_path, "live_i1")
    if with_live_run:
        register_active_run_dir(live)
    late = tmp_path / "target" / "run_results" / "late_i1"
    racer = threading.Thread(target=create_run_dir, args=(late,))

    def snapshot_then_start_a_run(target: Path) -> frozenset[str]:
        names = inflight_run_names(target)
        racer.start()
        racer.join(0.3)  # with the lock the racer is still blocked here; without it, it has already finished
        return names

    monkeypatch.setattr("abt.project.artifacts.inflight_run_names", snapshot_then_start_a_run)
    try:
        reset_artifacts_dir(tmp_path)
        racer.join(5)
        assert late.is_dir()
        assert (tmp_path / "target" / ".inflight" / "late_i1").exists()
        assert not other.exists()
        assert live.exists() is with_live_run
    finally:
        unregister_active_run_dir(late)
        if with_live_run:
            unregister_active_run_dir(live)


def test_reset_artifacts_dir_does_not_follow_a_symlinked_inflight_dir(tmp_path: Path) -> None:
    external = tmp_path / "external"
    external.mkdir()
    (external / "live_i1").touch()
    (external / "old").touch()
    _stale(external / "old")
    _make_run(tmp_path, "live_i1")
    (tmp_path / "target" / ".inflight").symlink_to(external, target_is_directory=True)

    reset_artifacts_dir(tmp_path)

    assert (external / "live_i1").exists()
    assert (external / "old").exists()
    assert not (tmp_path / "target" / ".inflight").is_symlink()


def test_reset_artifacts_dir_does_not_follow_a_symlinked_run_results_dir(tmp_path: Path) -> None:
    external = tmp_path / "external"
    (external / "live_i1").mkdir(parents=True)
    (external / "other").mkdir()
    markers = tmp_path / "target" / ".inflight"
    markers.mkdir(parents=True)
    (markers / "live_i1").touch()
    (tmp_path / "target" / "run_results").symlink_to(external, target_is_directory=True)

    reset_artifacts_dir(tmp_path)

    assert (external / "live_i1").is_dir()
    assert (external / "other").is_dir()
    assert not (tmp_path / "target" / "run_results").is_symlink()


def test_reset_artifacts_dir_clears_stale_markers_when_run_results_is_missing(tmp_path: Path) -> None:
    """A workflow marks its run dir before its first clone creates it, so ``.inflight`` can exist alone."""
    markers = tmp_path / "target" / ".inflight"
    markers.mkdir(parents=True)
    (markers / "live_i1").touch()
    (markers / "dead_i1").touch()
    _stale(markers / "dead_i1")

    reset_artifacts_dir(tmp_path)

    assert (markers / "live_i1").exists()
    assert not (markers / "dead_i1").exists()


def test_clean_project_keeps_a_run_still_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    live = _make_run(tmp_path, "live_i1")
    finished = _make_run(tmp_path, "finished_i1")
    register_active_run_dir(live)
    try:
        clean_project(tmp_path)
        assert (live / "run.log").is_file()
        assert not finished.exists()
    finally:
        unregister_active_run_dir(live)


def test_clean_project_removes_artifacts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    keep = tmp_path / "target" / "old.txt"
    keep.parent.mkdir(parents=True)
    keep.write_text("x", encoding="utf-8")
    art = clean_project(tmp_path)
    assert art.is_dir()
    assert not keep.is_file()


def test_load_template_vars_from_abt_yaml_stringifies_keys_preserves_values(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "profile: default\nvars:\n  channel_id: C09\n  nested:\n    k: v\n",
        encoding="utf-8",
    )
    out = load_template_vars_from_abt_yaml(tmp_path)
    assert out["channel_id"] == "C09"
    assert out["nested"] == {"k": "v"}
    assert all(isinstance(k, str) for k in out)


def test_load_template_vars_from_abt_yaml_non_mapping_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\nvars: not-a-dict\n", encoding="utf-8")
    assert load_template_vars_from_abt_yaml(tmp_path) == {}


def test_read_project_flags_bool_coerces_quoted_strings_and_numeric(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text('flags:\n  strict_tools: "false"\n')
    assert read_project_flags(tmp_path).strict_tools is False
    (tmp_path / "abt.yaml").write_text('flags:\n  strict_tools: "no"\n')
    assert read_project_flags(tmp_path).strict_tools is False
    (tmp_path / "abt.yaml").write_text("flags:\n  strict_tools: 1\n")
    assert read_project_flags(tmp_path).strict_tools is True
    (tmp_path / "abt.yaml").write_text("flags:\n  strict_tools: 0\n")
    assert read_project_flags(tmp_path).strict_tools is False


def test_read_project_flags_bool_unknown_string_still_truthy(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text('flags:\n  strict_tools: "maybe"\n')
    assert read_project_flags(tmp_path).strict_tools is True


def test_read_project_flags_bool_coerces_on_and_non_scalar(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text('flags:\n  strict_tools: "on"\n')
    assert read_project_flags(tmp_path).strict_tools is True
    (tmp_path / "abt.yaml").write_text("flags:\n  strict_tools: [1]\n")
    assert read_project_flags(tmp_path).strict_tools is True


@pytest.mark.parametrize(
    "body",
    [
        "config:\n  min_offload_chars: {}\n",
        "config:\n  mcp_tool_cache_ttl_seconds: not-a-float\n",
        "config:\n  recursion_limit: 0\n",
        "config:\n  checkpoint: sqlite\n",
        "config:\n  middleware: {run_timeout: {}}\n",
        "config:\n  general_purpose_subagent: maybe\n",
        "agents:\n  a:\n    config:\n      recursion_limit: -1\n",
    ],
)
def test_project_config_bad_values_are_compile_errors(tmp_path: Path, body: str) -> None:
    from abt.exceptions import ProjectConfigError

    (tmp_path / "abt.yaml").write_text(body)
    with pytest.raises(ProjectConfigError) as exc_info:
        ProjectConfig.from_abt_yaml(tmp_path)
    assert exc_info.value.code == "E_INVALID_PROJECT_CONFIG"


def test_bare_middleware_name_in_abt_yaml_means_no_config(tmp_path: Path) -> None:
    """``- todo_list`` is shorthand for ``- todo_list: {}``, as in agent frontmatter."""
    (tmp_path / "abt.yaml").write_text(
        "config:\n  middleware:\n    - todo_list\n    - run_timeout: {graceful_timeout_seconds: 5}\n"
        "agents:\n  a:\n    config:\n      middleware:\n        - todo_list\n",
        encoding="utf-8",
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.middleware == [{"todo_list": {}}, {"run_timeout": {"graceful_timeout_seconds": 5}}]
    assert cfg.for_agent("a").middleware is not None


def test_load_abt_yaml_top_level_sequence_yields_empty_mapping(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("- item\n", encoding="utf-8")
    assert ProjectConfig.from_abt_yaml(tmp_path).confluence_space == ""


def test_project_context_paths_not_mapping_uses_empty_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths: not-a-mapping\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.agents_dir == (tmp_path / "agents").resolve()


def test_project_context_mcps_non_string_falls_back_to_default_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  mcps: 99\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.mcps_dir == (tmp_path / "mcps").resolve()


def test_project_context_skills_non_sequence_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  skills: 123\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.skills_dirs == [(tmp_path / ".abt" / "skills").resolve()]


def test_project_context_skills_single_string_wraps_as_one_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  skills: custom_skills_dir\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.skills_dirs == [(tmp_path / "custom_skills_dir").resolve()]


def test_malformed_abt_yaml_raises_project_config_error(tmp_path: Path) -> None:
    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()
    (tmp_path / "abt.yaml").write_text("{unclosed", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="Failed to parse abt.yaml"):
        ProjectContext.from_root(tmp_path)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        pytest.param("config:\n  flags: {}\nconfig:\n  flags: {}\n", "config", id="top-level"),
        pytest.param(
            "config:\n  handlers:\n    fail_fast: false\n  handlers:\n    fail_fast: true\n", "handlers", id="nested"
        ),
    ],
)
def test_duplicate_abt_yaml_key_raises_instead_of_keeping_the_last(tmp_path: Path, text: str, key: str) -> None:
    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()
    (tmp_path / "abt.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ProjectConfigError, match=rf"(?s)Failed to parse abt.yaml.*duplicate key '{key}'"):
        ProjectContext.from_root(tmp_path)


def test_unreadable_abt_yaml_raises_project_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()
    cfg_path = tmp_path / "abt.yaml"
    cfg_path.write_text("paths:\n  agents: a\n", encoding="utf-8")

    real_read_text = Path.read_text

    def _boom(self: Path, *args, **kwargs):
        if self == cfg_path:
            raise OSError("permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _boom)
    with pytest.raises(ProjectConfigError, match="Failed to read abt.yaml"):
        ProjectContext.from_root(tmp_path)


def test_project_context_skills_non_string_entry_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  skills: [123, 'ok']\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="paths.skills"):
        ProjectContext.from_root(tmp_path)


def test_project_context_from_root_overrides_deep_merge_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: a1\n  tools: t1\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path, overrides={"paths": {"agents": "a2"}})
    assert ctx.agents_dir == (tmp_path / "a2").resolve()
    assert ctx.tools_dir == (tmp_path / "t1").resolve()


def test_unknown_config_key_is_error_with_suggestion(tmp_path: Path) -> None:
    """A typo like ``recursion_limt`` fails compile with a did-you-mean hint."""
    from abt.exceptions import ProjectConfigError

    (tmp_path / "abt.yaml").write_text("config:\n  recursion_limt: 64\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="did you mean 'recursion_limit'"):
        ProjectConfig.from_abt_yaml(tmp_path)
    (tmp_path / "abt.yaml").write_text("agents:\n  a:\n    config:\n      bogus: 1\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match=r"agents\.a\.config\.bogus"):
        ProjectConfig.from_abt_yaml(tmp_path)


def test_routing_and_source_fetch_timeouts_read_from_config(tmp_path: Path) -> None:
    """Regression: these keys must be read by from_abt_yaml, not silently ignored."""
    (tmp_path / "abt.yaml").write_text(
        "name: demo\nconfig:\n  routing_timeout_seconds: 33\n  source_fetch_timeout_seconds: 7\n",
        encoding="utf-8",
    )
    pc = ProjectConfig.from_abt_yaml(tmp_path)
    assert pc.routing_timeout_seconds == 33.0
    assert pc.source_fetch_timeout_seconds == 7.0


@pytest.mark.parametrize(
    ("dirs", "abt_yaml", "expected"),
    [
        pytest.param([], "", ".abt/skills", id="fresh-project"),
        pytest.param([".agents/skills"], "paths:\n  skills: [team]\n", "team", id="explicit-config-wins"),
    ],
)
def test_project_context_default_skills_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dirs, abt_yaml, expected
) -> None:
    """``.abt/skills`` by default, so abt skills don't mix with coding assistants' ``.agents/skills``."""
    from abt.project import clear_abt_yaml_cache

    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    for d in dirs:
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "abt.yaml").write_text(abt_yaml, encoding="utf-8")
    clear_abt_yaml_cache()
    ctx = ProjectContext.from_root(tmp_path)
    assert ctx.skills_dirs == [(tmp_path / expected).resolve()]


def test_artifacts_reset_preview_skips_a_run_still_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.project.artifacts import artifacts_reset_preview

    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    live = _make_run(tmp_path, "live_i1")
    finished = _make_run(tmp_path, "finished_i1")
    register_active_run_dir(live)
    try:
        doomed = artifacts_reset_preview(tmp_path)
        assert finished in doomed
        assert live not in doomed
        assert live.is_dir() and finished.is_dir()
    finally:
        unregister_active_run_dir(live)


def test_artifacts_reset_preview_matches_what_the_reset_removes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.project.artifacts import artifacts_reset_preview, reset_artifacts_dir

    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    live = _make_run(tmp_path, "live_i2")
    finished = _make_run(tmp_path, "finished_i2")
    stray = tmp_path / "target" / "manifest.json"
    stray.write_text("{}", encoding="utf-8")
    register_active_run_dir(live)
    try:
        doomed = artifacts_reset_preview(tmp_path)
        reset_artifacts_dir(tmp_path)
        assert not any(path.exists() for path in doomed)
        assert {finished, stray} <= set(doomed)
        assert live.is_dir()
    finally:
        unregister_active_run_dir(live)


def test_artifacts_reset_preview_lists_a_symlinked_target_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reset unlinks a symlinked ``target`` rather than walking through it."""
    from abt.project.artifacts import artifacts_reset_preview

    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    workspace = tmp_path / "ws"
    outside = tmp_path / "elsewhere"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "target").symlink_to(outside)
    assert artifacts_reset_preview(workspace) == [workspace.resolve() / "target"]


def test_watch_retention_defaults_and_abt_yaml_values(tmp_path: Path) -> None:
    assert ProjectConfig.from_abt_yaml(tmp_path).watch_retention.keep_runs == 20
    (tmp_path / "abt.yaml").write_text("config:\n  watch:\n    retention:\n      keep_runs: 5\n      prune: false\n")
    retention = ProjectConfig.from_abt_yaml(tmp_path).watch_retention
    assert (retention.keep_runs, retention.prune, retention.max_total_mb) == (5, False, 512.0)


def test_watch_retention_rejects_unknown_keys_and_negative_limits(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config:\n  watch:\n    retention:\n      keep_run: 5\n")
    with pytest.raises(ProjectConfigError, match="keep_run"):
        ProjectConfig.from_abt_yaml(tmp_path)
    (tmp_path / "abt.yaml").write_text("config:\n  watch:\n    retention:\n      keep_runs: -1\n")
    with pytest.raises(ProjectConfigError, match="keep_runs"):
        ProjectConfig.from_abt_yaml(tmp_path)
