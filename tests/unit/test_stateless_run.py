"""Tests for stateless run mode."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from abt.artifacts import write_manifest
from abt.artifacts.models import AgentResource
from abt.bootstrap import bootstrap_project
from abt.commands.compile import compile_enriched_manifest
from abt.commands.flags import resolve_invocation_flags
from abt.commands.stateless_guard import assert_stateless_compatible_dispatch
from abt.exceptions import AbtError
from abt.infra.config.settings import reset_settings
from abt.infra.stateless_run import export_run_artifacts, stateless_invocation, stateless_scratch
from abt.runner.cli_args import RunnerInvokeOptions
from abt.runner.preparation import _sync_prepare_run


def _write_minimal_project(root: Path) -> None:
    (root / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    agents = root / "agents"
    agents.mkdir()
    (agents / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent\n---\n\nYou are the leaf agent.\n",
        encoding="utf-8",
    )
    (root / "profiles.yaml").write_text(
        yaml.safe_dump(
            {
                "example": {
                    "target": "dev",
                    "outputs": {
                        "dev": {
                            "type": "bedrock",
                            "model_id": "test-model",
                            "region": "eu-central-1",
                            "credentials": {},
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )


def test_bootstrap_stateless_skips_manifest_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    with bootstrap_project(
        project_root=str(root),
        workspace=str(scratch),
        target=None,
        profiles_dir=None,
        stateless=True,
    ) as boot:
        assert boot.manifest.agents

    assert not (root / "target" / "manifest.json").exists()
    assert not (scratch / "target" / "manifest.json").exists()


def test_stateless_scratch_cleans_up_and_never_writes_project_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    with stateless_scratch(project_root=root) as scratch:
        with bootstrap_project(
            project_root=str(root),
            workspace=str(scratch),
            target=None,
            profiles_dir=None,
            stateless=True,
        ) as boot:
            write_manifest(boot.manifest, scratch / "target" / "manifest.json")
        assert scratch.is_dir()
        assert not (root / "target").exists()

    assert not scratch.exists()


def test_resolve_workspace_target_dir_uses_context_var(tmp_path: Path) -> None:
    from abt.contracts.workspace import (
        reset_agent_workspace_override,
        resolve_workspace_target_dir,
        set_agent_workspace_override,
    )

    root = tmp_path / "proj"
    scratch = tmp_path / "scratch"
    root.mkdir()
    scratch.mkdir()
    token = set_agent_workspace_override(scratch)
    try:
        assert resolve_workspace_target_dir(project_root=root) == scratch / "target"
    finally:
        reset_agent_workspace_override(token)


def test_stateless_scratch_restores_workspace_env_after_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", "/persistent/ws")
    monkeypatch.setenv("ABT_TARGET_DIR", "/persistent/ws/target")

    with stateless_scratch(project_root=root) as scratch:
        with bootstrap_project(
            project_root=str(root),
            workspace=str(scratch),
            target=None,
            profiles_dir=None,
            stateless=True,
        ):
            from abt.contracts.workspace import resolve_agent_workspace_dir

            assert resolve_agent_workspace_dir(project_root=root) == scratch.resolve()
            assert os.environ["AGENT_WORKSPACE_DIR"] == "/persistent/ws"
            assert os.environ["ABT_TARGET_DIR"] == "/persistent/ws/target"

    assert os.environ["AGENT_WORKSPACE_DIR"] == "/persistent/ws"
    assert os.environ["ABT_TARGET_DIR"] == "/persistent/ws/target"


def test_prepare_stateless_run_options_rejects_artifact_dir_without_stateless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    monkeypatch.setenv("ABT_ARTIFACT_DIR", "/tmp/out")
    monkeypatch.delenv("ABT_STATELESS", raising=False)
    reset_settings()
    with pytest.raises(AbtError, match="--artifact-dir requires --stateless"):
        resolve_invocation_flags(project_root=str(root), command="run", cli={})


def test_runner_cli_rejects_env_artifact_dir_without_stateless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    monkeypatch.setenv("ABT_ARTIFACT_DIR", "/tmp/out")
    monkeypatch.delenv("ABT_STATELESS", raising=False)
    reset_settings()
    with pytest.raises(ValueError, match="--artifact-dir requires --stateless"):
        parse_runner_cli_args(["run", "-s", "leaf", "-p", "hi"], {"project_root": str(root)})


def test_stateless_invocation_ignores_workspace(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    user_ws = tmp_path / "user-workspace"
    user_ws.mkdir()

    with stateless_invocation(project_root=root, workspace=str(user_ws), stateless=True) as exec_ws:
        assert exec_ws is not None
        assert Path(exec_ws).resolve() != user_ws.resolve()

    with stateless_invocation(project_root=root, workspace=str(user_ws), stateless=False) as exec_ws:
        assert exec_ws == str(user_ws)


def test_stateless_scratch_rejects_scratch_inside_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile as tempfile_mod

    root = tmp_path / "proj"
    root.mkdir()
    inner = root / ".scratch"
    inner.mkdir()

    def _mkdtemp_inside_project(*, prefix: str = "") -> str:
        dest = inner / f"{prefix}test"
        dest.mkdir()
        return str(dest)

    monkeypatch.setattr(tempfile_mod, "mkdtemp", _mkdtemp_inside_project)
    with pytest.raises(AbtError, match="outside the project root"):
        with stateless_scratch(project_root=root):
            pass


def test_stateless_scratch_always_uses_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    user_ws = tmp_path / "user-workspace"
    user_ws.mkdir()
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(user_ws))
    with stateless_scratch(project_root=root) as scratch:
        assert scratch.is_dir()
        assert scratch != user_ws.resolve()
        assert not _path_is_under(scratch, user_ws)

    assert not scratch.exists()


def _path_is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def test_compile_cache_root_expands_user(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from abt.artifacts.compile_cache import compile_cache_root

    home_cache = tmp_path / "cache"
    monkeypatch.setenv("ABT_COMPILE_CACHE_DIR", f"~/{home_cache.name}")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert compile_cache_root() == home_cache.resolve()


@pytest.fixture
def default_cache_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A system temp dir standing in for a shared ``/tmp``, with the default-root cache cleared."""
    from abt.artifacts import compile_cache

    monkeypatch.delenv("ABT_COMPILE_CACHE_DIR", raising=False)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    compile_cache._default_compile_cache_root.cache_clear()
    yield tmp_path
    compile_cache._default_compile_cache_root.cache_clear()


def test_default_compile_cache_is_a_private_per_user_dir(default_cache_tmp: Path) -> None:
    from abt.artifacts.compile_cache import compile_cache_root

    root = compile_cache_root()

    assert root.parent == default_cache_tmp
    assert root.name.startswith("abt-compile-cache")
    assert root.stat().st_mode & 0o777 == 0o700
    assert compile_cache_root() == root


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="ownership checks are POSIX only")
def test_default_compile_cache_ignores_a_directory_that_others_can_write(default_cache_tmp: Path) -> None:
    """On a shared /tmp another user can pre-create the predictable name and plant a manifest in it."""
    from abt.artifacts.compile_cache import compile_cache_root

    planted = default_cache_tmp / f"abt-compile-cache-{os.getuid()}"
    planted.mkdir()
    planted.chmod(0o777)

    root = compile_cache_root()

    assert root != planted
    assert root.stat().st_mode & 0o777 == 0o700
    assert compile_cache_root() == root, "write and read must agree on the fallback directory"


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="symlinks to a foreign dir are POSIX only")
def test_default_compile_cache_ignores_a_symlink_at_the_predictable_name(default_cache_tmp: Path) -> None:
    from abt.artifacts.compile_cache import compile_cache_root

    elsewhere = default_cache_tmp / "elsewhere"
    elsewhere.mkdir()
    (default_cache_tmp / f"abt-compile-cache-{os.getuid()}").symlink_to(elsewhere, target_is_directory=True)

    assert compile_cache_root() != elsewhere


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="ownership checks are POSIX only")
def test_default_compile_cache_closes_a_directory_others_can_only_read(default_cache_tmp: Path) -> None:
    """A 0755 directory of ours holds nothing of anyone else's, but files written in it would be world-readable."""
    from abt.artifacts.compile_cache import compile_cache_root

    open_dir = default_cache_tmp / f"abt-compile-cache-{os.getuid()}"
    open_dir.mkdir()
    open_dir.chmod(0o755)

    root = compile_cache_root()

    assert root == open_dir
    assert root.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("planted", ["file", "dangling_symlink"])
def test_default_compile_cache_falls_back_when_the_name_is_not_a_directory(
    default_cache_tmp: Path, planted: str
) -> None:
    """An attacker pre-creating the name as a file or a dangling symlink must not make compile fail."""
    from abt.artifacts.compile_cache import compile_cache_root

    name = default_cache_tmp / f"abt-compile-cache-{os.getuid() if hasattr(os, 'getuid') else ''}".rstrip("-")
    if planted == "file":
        name.write_text("not a directory")
    else:
        name.symlink_to(default_cache_tmp / "does-not-exist")

    root = compile_cache_root()

    assert root != name
    assert root.is_dir()


def test_export_run_artifacts_copies_latest_run_dir(tmp_path: Path) -> None:
    rr = tmp_path / "run_results"
    run_dir = rr / "20260101_abc12345"
    run_dir.mkdir(parents=True)
    (run_dir / "run_results.json").write_text("{}", encoding="utf-8")
    dest_root = tmp_path / "artifacts"
    copied = export_run_artifacts(run_results_dir=rr, artifact_dir=dest_root)
    assert copied is not None
    assert (dest_root / run_dir.name / "run_results.json").is_file()


def test_export_run_artifacts_leaves_out_offloaded_media_but_keeps_other_blobs_dirs(tmp_path: Path) -> None:
    rr = tmp_path / "run_results"
    run_dir = rr / "20260101_abc12345"
    (run_dir / "blobs").mkdir(parents=True)
    (run_dir / "blobs" / "deadbeef").write_bytes(b"user image")
    (run_dir / "report" / "blobs").mkdir(parents=True)
    (run_dir / "report" / "blobs" / "kept.txt").write_text("tool output", encoding="utf-8")
    (run_dir / "run_results.json").write_text("{}", encoding="utf-8")
    copied = export_run_artifacts(run_results_dir=rr, artifact_dir=tmp_path / "artifacts")
    assert copied is not None
    assert not (copied / "blobs").exists()
    assert (copied / "report" / "blobs" / "kept.txt").is_file()


def test_export_run_artifacts_expands_user(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rr = tmp_path / "run_results"
    run_dir = rr / "20260101_abc12345"
    run_dir.mkdir(parents=True)
    (run_dir / "run_results.json").write_text("{}", encoding="utf-8")
    home_out = tmp_path / "out"
    monkeypatch.setenv("HOME", str(tmp_path))
    copied = export_run_artifacts(run_results_dir=rr, artifact_dir=Path(f"~/{home_out.name}"))
    assert copied is not None
    assert (home_out / run_dir.name / "run_results.json").is_file()


def test_parallel_stateless_prepare_different_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.setenv("ABT_COMPILE_CACHE_DIR", str(tmp_path / "compile-cache"))

    def _prepare(vars_value: str) -> tuple[Path, Path]:
        opts = RunnerInvokeOptions(
            command="run",
            project_root=str(root),
            select="leaf",
            prompt="hi",
            cli_vars={"x": vars_value},
            stateless=True,
            profiles_dir=None,
        )
        with stateless_scratch(project_root=root) as scratch:
            opts.workspace = str(scratch)
            prep = _sync_prepare_run(opts, None)
            project_target = root / "target"
            assert not project_target.exists() or not any(project_target.iterdir())
            return scratch, prep.run_results_dir

    with ThreadPoolExecutor(max_workers=2) as pool:
        pairs = list(pool.map(_prepare, ["one", "two"]))

    scratches = [p[0] for p in pairs]
    assert scratches[0] != scratches[1]


def test_compile_enriched_manifest_stateless_uses_shared_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    (root / "abt.yaml").write_text("profile: example\nvars:\n  x: default\n", encoding="utf-8")
    (root / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent\n---\n\nHello {{ var('x') }}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ABT_COMPILE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    from abt.project import ProjectContext

    scratch1 = tmp_path / "s1"
    scratch1.mkdir()
    scratch2 = tmp_path / "s2"
    scratch2.mkdir()
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch1))
    ctx1 = ProjectContext.from_root(root)

    first = compile_enriched_manifest(
        root, cli_vars={"x": "a"}, project_ctx=ctx1, stateless=True, use_partial_parse=False
    )
    assert first.agents

    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch2))
    ctx2 = ProjectContext.from_root(root)
    second = compile_enriched_manifest(
        root,
        cli_vars={"x": "a"},
        project_ctx=ctx2,
        stateless=True,
        use_partial_parse=False,
    )
    assert second.metadata.invocation_id == first.metadata.invocation_id
    assert not (scratch2 / "target" / "partial_parse.msgpack").exists()


def test_compile_enriched_manifest_partial_parse_rehydrates_remote_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``abt compile``'s actual cache-hit path must rehydrate ``target/skills/``.

    ``compile_enriched_manifest`` (not :func:`abt.artifacts.compile_manifest`) is what
    ``abt compile`` / dispatch call: its local partial-parse branch has its own early
    ``return cached`` on a cache hit, bypassing ``run_finalize_phase`` — the only place
    remote ``github(...)`` skills are normally fetched.
    """
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")

    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    (root / "agents" / "leaf.md").write_text(
        "---\n"
        "name: leaf\n"
        "description: uses a remote skill\n"
        "skills:\n"
        "  - github(org/repo/skills/x/SKILL.md@main)\n"
        "---\n\n"
        "body\n",
        encoding="utf-8",
    )

    first = compile_enriched_manifest(root, use_partial_parse=True)
    skill_path = root / "target" / "skills" / "github" / "org--repo--x--main" / "SKILL.md"
    assert skill_path.is_file(), "sanity: first compile must fetch+materialize the remote skill"

    import shutil

    shutil.rmtree(root / "target" / "skills")
    assert not skill_path.exists()

    second = compile_enriched_manifest(root, use_partial_parse=True)
    assert second.metadata.invocation_id == first.metadata.invocation_id, (
        "same inputs must serve the cached manifest, not recompile"
    )
    assert skill_path.is_file(), "cache hit must rehydrate missing target/skills/ entries"


def test_compile_enriched_manifest_stateless_rehydrates_remote_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same regression for the ``stateless`` shared-cache branch."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    monkeypatch.setenv("ABT_COMPILE_CACHE_DIR", str(tmp_path / "cache"))

    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    (root / "agents" / "leaf.md").write_text(
        "---\n"
        "name: leaf\n"
        "description: uses a remote skill\n"
        "skills:\n"
        "  - github(org/repo/skills/x/SKILL.md@main)\n"
        "---\n\n"
        "body\n",
        encoding="utf-8",
    )

    scratch1 = tmp_path / "s1"
    scratch1.mkdir()
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch1))
    first = compile_enriched_manifest(root, stateless=True, use_partial_parse=False)
    skill_path = scratch1 / "target" / "skills" / "github" / "org--repo--x--main" / "SKILL.md"
    assert skill_path.is_file(), "sanity: first compile must fetch+materialize the remote skill"

    import shutil

    shutil.rmtree(scratch1 / "target" / "skills")
    assert not skill_path.exists()

    second = compile_enriched_manifest(root, stateless=True, use_partial_parse=False)
    assert second.metadata.invocation_id == first.metadata.invocation_id, (
        "same inputs must serve the shared stateless cache, not recompile"
    )
    assert skill_path.is_file(), "stateless cache hit must rehydrate missing target/skills/ entries"


def test_validate_stateless_cli_artifact_dir_requires_stateless(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    with pytest.raises(AbtError, match="--artifact-dir requires --stateless"):
        resolve_invocation_flags(
            project_root=str(root),
            command="run",
            cli={"artifact_dir": "/tmp/out"},
        )


def test_resolve_stateless_from_abt_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: true\n", encoding="utf-8")
    monkeypatch.delenv("ABT_STATELESS", raising=False)
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.stateless is True
    assert flags.artifact_dir is None


def test_resolve_stateless_env_overrides_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: true\n", encoding="utf-8")
    monkeypatch.setenv("ABT_STATELESS", "0")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.stateless is False


def test_resolve_yaml_artifact_dir_ignored_when_stateless_disabled_via_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text(
        "flags:\n  stateless: true\n  artifact_dir: /yaml/out\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ABT_STATELESS", "0")
    monkeypatch.delenv("ABT_ARTIFACT_DIR", raising=False)
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.stateless is False
    assert flags.artifact_dir is None


def test_resolve_stateless_cli_overrides_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    monkeypatch.setenv("ABT_STATELESS", "0")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={"stateless": True})
    assert flags.stateless is True


def test_resolve_artifact_dir_from_env_and_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text(
        "flags:\n  stateless: true\n  artifact_dir: /yaml/out\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ABT_ARTIFACT_DIR", raising=False)
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.artifact_dir == "/yaml/out"

    monkeypatch.setenv("ABT_ARTIFACT_DIR", "/env/out")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.artifact_dir == "/env/out"

    flags = resolve_invocation_flags(
        project_root=str(root),
        command="run",
        cli={"artifact_dir": "/cli/out", "stateless": True},
    )
    assert flags.artifact_dir == "/cli/out"


def _compiled(root: Path, checkpoint: dict | None = None):
    """The compiled project config a real compile of *root* would put on the manifest."""
    from abt.artifacts.models import CompiledProjectConfig
    from abt.checkpoint import CheckpointConfig
    from abt.project import ProjectConfig

    pc = ProjectConfig.from_abt_yaml(root).model_dump(exclude={"handlers", "checkpoint"})
    return CompiledProjectConfig.model_validate(
        {**pc, "checkpoint": CheckpointConfig(**checkpoint) if checkpoint else None}
    )


def _hitl_agent(name: str = "hitl_flow") -> AgentResource:
    return AgentResource(
        unique_id=f"agent.proj.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="You are helpful.",
        approvals={"use": "slack_hitl"},
    )


def test_assert_stateless_compatible_dispatch_rejects_memory_checkpoint(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("approvals:\n  enabled: true\n", encoding="utf-8")
    from abt.artifacts.models import ManifestMetadata, WritableManifest

    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="inv-test",
            project_name="proj",
        ),
        agents={"hitl_flow": _hitl_agent()},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        project_config=_compiled(root),
    )
    with pytest.raises(AbtError) as exc_info:
        assert_stateless_compatible_dispatch(manifest, "hitl_flow", root, kind="agent")
    assert exc_info.value.code == "E_STATELESS_APPROVALS"


def test_assert_stateless_compatible_dispatch_allows_external_checkpoint_and_store(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text(
        "approvals:\n  enabled: true\n  store:\n    backend: dynamodb\n    config:\n      table_name: t\n",
        encoding="utf-8",
    )
    from abt.artifacts.models import ManifestMetadata, WritableManifest

    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="inv-test",
            project_name="proj",
        ),
        agents={"hitl_flow": _hitl_agent()},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        project_config=_compiled(
            root, {"backend": "dynamodb", "config": {"table_name": "chk", "region_name": "eu-central-1"}}
        ),
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert_stateless_compatible_dispatch(
        manifest,
        "hitl_flow",
        root,
        kind="agent",
        workspace=scratch,
    )


def test_assert_stateless_compatible_dispatch_rejects_ephemeral_over_dynamodb(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text(
        "approvals:\n  enabled: true\n  store:\n    backend: dynamodb\n",
        encoding="utf-8",
    )
    from abt.artifacts.models import ManifestMetadata, WritableManifest

    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="inv-test",
            project_name="proj",
        ),
        agents={"hitl_flow": _hitl_agent()},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        project_config=_compiled(root, {"backend": "dynamodb"}),
    )
    with pytest.raises(AbtError) as exc_info:
        assert_stateless_compatible_dispatch(
            manifest,
            "hitl_flow",
            root,
            kind="agent",
            checkpoint_ephemeral=True,
        )
    assert exc_info.value.code == "E_STATELESS_APPROVALS"


def test_assert_stateless_compatible_dispatch_rejects_default_sqlite_approval_store(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("approvals:\n  enabled: true\n", encoding="utf-8")
    from abt.artifacts.models import ManifestMetadata, WritableManifest

    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="inv-test",
            project_name="proj",
        ),
        agents={"hitl_flow": _hitl_agent()},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        project_config=_compiled(
            root, {"backend": "dynamodb", "config": {"table_name": "t", "region_name": "eu-central-1"}}
        ),
    )
    with pytest.raises(AbtError, match="approval store"):
        assert_stateless_compatible_dispatch(manifest, "hitl_flow", root, kind="agent")


def test_assert_stateless_compatible_dispatch_rejects_default_sqlite_under_temp_scratch(
    tmp_path: Path,
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text(
        "approvals:\n  enabled: true\n  store:\n    backend: dynamodb\n",
        encoding="utf-8",
    )
    from abt.artifacts.models import ManifestMetadata, WritableManifest

    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="inv-test",
            project_name="proj",
        ),
        agents={"hitl_flow": _hitl_agent()},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        project_config=_compiled(root, {"backend": "sqlite"}),
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with pytest.raises(AbtError, match="checkpoint"):
        assert_stateless_compatible_dispatch(
            manifest,
            "hitl_flow",
            root,
            kind="agent",
            workspace=scratch,
        )


def test_apply_env_skips_workspace_publish_when_context_var_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    scratch = tmp_path / "scratch"
    root.mkdir()
    scratch.mkdir()
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", "/persistent/ws")
    monkeypatch.setenv("ABT_TARGET_DIR", "/persistent/ws/target")
    from abt.contracts.workspace import reset_agent_workspace_override, set_agent_workspace_override
    from abt.project import ProjectContext

    token = set_agent_workspace_override(scratch)
    try:
        ctx = ProjectContext.from_root(root)
        assert ctx.workspace == scratch.resolve()
        ctx.apply_env()
        assert os.environ["AGENT_WORKSPACE_DIR"] == "/persistent/ws"
        assert os.environ["ABT_TARGET_DIR"] == "/persistent/ws/target"
    finally:
        reset_agent_workspace_override(token)


def test_resolve_artifact_run_id_prefers_explicit_and_run_results_json(tmp_path: Path) -> None:
    from abt.infra.stateless_run import resolve_artifact_run_id

    rr = tmp_path / "run_results"
    older = rr / "20260101_older"
    newer = rr / "20260101_newer"
    noise = rr / "20260101_noise"
    older.mkdir(parents=True)
    newer.mkdir(parents=True)
    noise.mkdir(parents=True)
    (older / "run_results.json").write_text("{}", encoding="utf-8")
    (newer / "run_results.json").write_text("{}", encoding="utf-8")
    import time

    time.sleep(0.01)
    os.utime(newer, (time.time(), time.time()))

    assert resolve_artifact_run_id(rr, run_id="20260101_older") == "20260101_older"
    assert resolve_artifact_run_id(rr) == "20260101_newer"


def test_runner_compile_accepts_stateless_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    monkeypatch.delenv("ABT_STATELESS", raising=False)
    reset_settings()
    opts = parse_runner_cli_args(["compile", "--stateless", "--project-root", str(root)], {})
    assert opts.command == "compile"
    assert opts.stateless is True
    assert opts.artifact_dir is None


def test_runner_compile_rejects_artifact_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    monkeypatch.delenv("ABT_STATELESS", raising=False)
    reset_settings()
    with pytest.raises(ValueError, match="--artifact-dir is only supported"):
        parse_runner_cli_args(
            ["compile", "--stateless", "--artifact-dir", "/tmp/out", "--project-root", str(root)],
            {},
        )


def test_runner_compile_stateless_skips_project_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from abt.runner.core import AbtRunner

    root = tmp_path / "proj"
    root.mkdir()
    _write_minimal_project(root)
    monkeypatch.setenv("ABT_COMPILE_CACHE_DIR", str(tmp_path / "compile-cache"))
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    runner = AbtRunner(project_root=str(root))
    res = asyncio.run(runner.ainvoke(["compile", "--stateless"]))
    assert res.success, res.exception
    project_target = root / "target"
    assert not project_target.exists() or not any(project_target.iterdir())


def test_runner_file_log_capture_uses_stateless_scratch(tmp_path: Path) -> None:
    import logging

    from abt.runner.cli_args import RunnerInvokeOptions
    from abt.runner.core import _runner_file_log_capture

    project_root = tmp_path / "proj"
    project_root.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    opts = RunnerInvokeOptions(command="compile", project_root=str(project_root), stateless=True)

    root = logging.getLogger()
    prev_root_level = root.level
    root.setLevel(logging.WARNING)
    try:
        with _runner_file_log_capture(opts, exec_workspace=str(scratch), debug=False, configure_logging=True):
            logging.getLogger("abt.test.stateless").info("stateless-runner-log")
    finally:
        root.setLevel(prev_root_level)

    assert (scratch / "logs" / "abt.log").read_text(encoding="utf-8").count("stateless-runner-log") == 1
    assert not (project_root / "logs" / "abt.log").exists()
