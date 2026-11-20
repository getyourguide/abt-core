"""Unit tests for abt publish module."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.artifacts.models import (
    AgentResource,
    ManifestMetadata,
    WritableManifest,
)
from abt.publish.config import PublishConfig
from abt.publish.strip import strip_manifest_for_publish
from abt.publish.uploaders import UPLOADER_REGISTRY, LocalManifestUploader


def _make_manifest(agents: dict | None = None) -> WritableManifest:
    """Helper to build a minimal manifest for testing."""
    if agents is None:
        agents = {}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.6.0",
            generated_at="2026-06-06T10:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents=agents,
        parent_map={n: [] for n in agents},
        child_map={n: [] for n in agents},
        skills=[],
        mcps=[],
    )


def _make_agent(name: str, *, access: str = "private", origin: str = "local") -> AgentResource:
    return AgentResource(
        unique_id=f"agent.test.{name}",
        name=name,
        description=f"Test agent {name}",
        source_path=f"agents/{name}.md",
        system_prompt=f"You are {name}.",
        raw_system_prompt=f"# {name}\nraw prompt",
        runtime_system_prompt=f"You are {name}.",
        access=access,
        origin=origin,
        few_shots=["example1", "example2"],
    )


class TestStripManifest:
    def test_strips_private_agents(self):
        manifest = _make_manifest(
            {
                "public-agent": _make_agent("public-agent", access="public"),
                "private-agent": _make_agent("private-agent", access="private"),
            }
        )
        result = strip_manifest_for_publish(manifest)
        assert "public-agent" in result["agents"]
        assert "private-agent" not in result["agents"]

    def test_strips_loom_agents(self):
        manifest = _make_manifest(
            {
                "local-public": _make_agent("local-public", access="public", origin="local"),
                "loom-public": _make_agent("loom-public", access="public", origin="loom:upstream"),
            }
        )
        result = strip_manifest_for_publish(manifest)
        assert "local-public" in result["agents"]
        assert "loom-public" not in result["agents"]

    def test_strips_internal_fields(self):
        manifest = _make_manifest({"agent": _make_agent("agent", access="public")})
        result = strip_manifest_for_publish(manifest)
        agent = result["agents"]["agent"]
        assert "raw_system_prompt" not in agent
        assert "few_shots" not in agent
        assert "on_success" not in agent
        assert "on_failure" not in agent
        assert agent["system_prompt"] == "You are agent."

    def test_strip_prompts_option(self):
        manifest = _make_manifest({"agent": _make_agent("agent", access="public")})
        result = strip_manifest_for_publish(manifest, strip_prompts=True)
        agent = result["agents"]["agent"]
        assert agent["system_prompt"] == ""
        assert agent["runtime_system_prompt"] == ""

    def test_includes_published_at(self):
        manifest = _make_manifest({"agent": _make_agent("agent", access="public")})
        result = strip_manifest_for_publish(manifest)
        assert "published_at" in result["metadata"]

    def test_no_internal_collections(self):
        manifest = _make_manifest({"agent": _make_agent("agent", access="public")})
        result = strip_manifest_for_publish(manifest)
        assert "contexts" not in result
        assert "prompts" not in result
        assert "test_suites" not in result
        assert "handlers" not in result

    def test_filters_parent_child_maps(self):
        manifest = _make_manifest(
            {
                "a": _make_agent("a", access="public"),
                "b": _make_agent("b", access="private"),
            }
        )
        manifest = manifest.model_copy(update={"parent_map": {"a": ["b"], "b": []}, "child_map": {"a": [], "b": ["a"]}})
        result = strip_manifest_for_publish(manifest)
        assert result["parent_map"]["a"] == []
        assert "b" not in result["parent_map"]

    def test_empty_manifest_raises_nothing(self):
        manifest = _make_manifest({})
        result = strip_manifest_for_publish(manifest)
        assert result["agents"] == {}


class TestPublishConfig:
    def test_valid_config(self):
        config = PublishConfig.model_validate(
            {
                "version": "1.0.0",
                "strip_prompts": True,
                "targets": [{"type": "s3", "config": {"bucket": "my-bucket", "key": "manifest.json"}}],
            }
        )
        assert config.version == "1.0.0"
        assert config.strip_prompts is True
        assert len(config.targets) == 1
        assert config.targets[0].type == "s3"

    def test_minimal_config(self):
        config = PublishConfig.model_validate({"targets": [{"type": "local", "config": {"path": "/tmp/m.json"}}]})
        assert config.version is None
        assert config.strip_prompts is False

    def test_rejects_unknown_fields(self):
        with pytest.raises(ValueError, match="extra_forbidden"):
            PublishConfig.model_validate({"targets": [], "unknown_field": True})


class TestUploaders:
    def test_registry_has_all_types(self):
        assert sorted(UPLOADER_REGISTRY.keys()) == ["http", "local", "s3"]

    def test_local_uploader(self, tmp_path: Path):
        uploader = LocalManifestUploader()
        dest = tmp_path / "published" / "manifest.json"
        result = uploader.upload(b'{"test": true}', {"path": str(dest)})
        assert dest.is_file()
        assert json.loads(dest.read_text()) == {"test": True}
        assert result == str(dest)

    def test_s3_uploader(self):
        with patch("boto3.client") as mock_boto:
            from abt.publish.uploaders import S3ManifestUploader

            mock_client = MagicMock()
            mock_boto.return_value = mock_client
            uploader = S3ManifestUploader()
            result = uploader.upload(b'{"data": 1}', {"bucket": "my-bucket", "key": "path/manifest.json"})
            mock_client.put_object.assert_called_once_with(
                Bucket="my-bucket",
                Key="path/manifest.json",
                Body=b'{"data": 1}',
                ContentType="application/json",
            )
            assert result == "s3://my-bucket/path/manifest.json"


class TestInjectProjectName:
    def test_replaces_in_nested_dict(self):
        from abt.commands.publish import _inject_project_name

        config = {
            "bucket": "artifacts",
            "key": "{{ project_name }}/manifest.json",
            "nested": {"path": "{{ project_name }}/x"},
        }
        result = _inject_project_name(config, "my-project")
        assert result["key"] == "my-project/manifest.json"
        assert result["nested"]["path"] == "my-project/x"

    def test_replaces_inside_list_values(self):
        from abt.commands.publish import _inject_project_name

        config = {"tags": ["{{ project_name }}-artifacts", "static"], "targets": [{"path": "{{ project_name }}/a"}]}
        result = _inject_project_name(config, "my-project")
        assert result["tags"] == ["my-project-artifacts", "static"]
        assert result["targets"] == [{"path": "my-project/a"}]


class _Recompiled(Exception):
    """Sentinel raised by the patched compile so the test can prove it was reached."""


def _write_project_with_manifest(root: Path, *, beta_compiled: bool) -> None:
    from abt.artifacts.io import write_manifest
    from abt.commands.compile import workspace_manifest_path
    from abt.project import ProjectContext

    (root / "abt.yaml").write_text("name: test-project\n", encoding="utf-8")
    (root / "agents").mkdir(parents=True, exist_ok=True)
    alpha = AgentResource(
        unique_id="agent.test-project.alpha",
        name="alpha",
        description="d",
        source_path="agents/alpha.md",
        system_prompt="You are alpha.",
        runtime_system_prompt="You are alpha.",
        access="public",
    )
    beta = AgentResource(
        unique_id="agent.test-project.beta",
        name="beta",
        description="d",
        source_path="agents/beta.md",
        system_prompt="You are beta." if beta_compiled else "",
        runtime_system_prompt="You are beta." if beta_compiled else "",
        access="public",
        compiled=beta_compiled,
    )
    manifest = _make_manifest({"alpha": alpha, "beta": beta})
    path = workspace_manifest_path(ProjectContext.from_root(root))
    path.parent.mkdir(parents=True, exist_ok=True)
    write_manifest(manifest, path)


def test_publish_recompiles_a_partial_manifest(tmp_path: Path, monkeypatch) -> None:
    """A manifest left by `abt run -s a` must not be shipped as if it were the project."""
    from abt.commands.publish import publish_project

    _write_project_with_manifest(tmp_path, beta_compiled=False)

    def boom(root, *, target=None, profiles_dir=None):
        raise _Recompiled

    monkeypatch.setattr("abt.commands.compile.compile_project", boom)
    with pytest.raises(_Recompiled):
        publish_project(tmp_path, local_only=True, dry_run=True)


def test_publish_does_not_recompile_a_complete_manifest(tmp_path: Path, monkeypatch) -> None:
    from abt.commands.publish import publish_project

    _write_project_with_manifest(tmp_path, beta_compiled=True)

    def boom(root, *, target=None, profiles_dir=None):
        raise _Recompiled

    monkeypatch.setattr("abt.commands.compile.compile_project", boom)
    try:
        publish_project(tmp_path, local_only=True, dry_run=True)
    except _Recompiled:  # pragma: no cover - the failure this test exists to catch
        pytest.fail("publish recompiled a manifest that was already complete")
    except Exception:
        # Anything else is downstream of the decision under test (uploader/config paths);
        # this test only asserts that the recompile branch was NOT taken.
        pass


def test_publish_cli_error_has_a_single_error_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from abt.cli import _cli

    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "solo.md").write_text("---\ndescription: private agent\n---\nHi.\n", encoding="utf-8")

    result = CliRunner().invoke(_cli, ["publish", "--local", "--dry-run", "--project-root", str(tmp_path)])

    assert result.exit_code == 2, result.output
    assert "ERROR: No agents with 'access: public' found" in result.output
    assert "ERROR: ERROR:" not in result.output


_REMOTE_SKILL = "github(owner/repo/skills/review/SKILL.md)"


def _write_project_with_remote_skill(root: Path, *, alpha_access: str) -> None:
    """``alpha`` declares a remote skill; ``beta`` is a public agent with no skills."""
    from abt.artifacts.io import write_manifest
    from abt.commands.compile import workspace_manifest_path
    from abt.project import ProjectContext

    (root / "abt.yaml").write_text("name: test-project\n", encoding="utf-8")
    (root / "agents").mkdir(parents=True, exist_ok=True)
    (root / "agents" / "alpha.md").write_text(
        f"---\ndescription: d\naccess: {alpha_access}\nskills:\n  - {_REMOTE_SKILL}\n---\n\nYou are alpha.\n",
        encoding="utf-8",
    )
    alpha = AgentResource(
        unique_id="agent.test-project.alpha",
        name="alpha",
        description="d",
        source_path="agents/alpha.md",
        system_prompt="You are alpha.",
        runtime_system_prompt="You are alpha.",
        access=alpha_access,
    )
    beta = AgentResource(
        unique_id="agent.test-project.beta",
        name="beta",
        description="d",
        source_path="agents/beta.md",
        system_prompt="You are beta.",
        runtime_system_prompt="You are beta.",
        access="public",
    )
    manifest = _make_manifest({"alpha": alpha, "beta": beta})
    path = workspace_manifest_path(ProjectContext.from_root(root))
    path.parent.mkdir(parents=True, exist_ok=True)
    write_manifest(manifest, path)


def _materialize_remote_skill(root: Path) -> None:
    from abt.project import ProjectContext
    from abt.skills.refs import parse_skill_entry, slug_from_ref

    ref = parse_skill_entry(_REMOTE_SKILL)
    skill_dir = ProjectContext.from_root(root).workspace / "target" / "skills" / ref.provider / slug_from_ref(ref)
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: review\ndescription: d\n---\nbody\n", encoding="utf-8")


def test_publish_blocks_public_agent_with_unresolved_remote_skill(tmp_path: Path) -> None:
    """A remote skill that never materialized would ship as a manifest missing that skill, so publish refuses."""
    from abt.commands.publish import publish_project
    from abt.exceptions import AbtError

    _write_project_with_remote_skill(tmp_path, alpha_access="public")

    with pytest.raises(AbtError) as excinfo:
        publish_project(tmp_path, local_only=True, dry_run=True)

    assert excinfo.value.code == "E_PUBLISH_REMOTE_SKILL_MISSING"
    assert "alpha" in str(excinfo.value)


def test_publish_ignores_unresolved_remote_skill_of_private_agent(tmp_path: Path) -> None:
    """Private agents are stripped before upload, so their skills cannot leak or make the publish incomplete."""
    from abt.commands.publish import publish_project

    _write_project_with_remote_skill(tmp_path, alpha_access="private")

    result = publish_project(tmp_path, local_only=True, dry_run=True)

    assert result.agents_published == 1


def test_publish_passes_once_remote_skill_is_materialized(tmp_path: Path) -> None:
    from abt.commands.publish import publish_project

    _write_project_with_remote_skill(tmp_path, alpha_access="public")
    _materialize_remote_skill(tmp_path)

    result = publish_project(tmp_path, local_only=True, dry_run=True)

    assert result.agents_published == 2
