"""Unit tests for compile-time local ``skills:`` ref validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts.compile_workflow.phase_finalize import _expand_skill_names, _validate_local_skill_refs
from abt.artifacts.compile_workflow.types import WirePhaseResult
from abt.artifacts.models import AgentResource, SkillResource
from abt.exceptions import CompilationError


def _make_agent(skills: list[str]) -> AgentResource:
    return AgentResource(
        unique_id="agent.p.test-agent",
        name="test-agent",
        description="test",
        source_path="agents/test-agent.md",
        system_prompt="You are test.",
        skills=skills,
    )


def _make_wired(agents: dict[str, AgentResource]) -> WirePhaseResult:
    return WirePhaseResult(agent_resources=agents, prompt_resources={}, exposure_resources={})


@pytest.fixture
def package_root(tmp_path: Path) -> Path:
    skill_dir = tmp_path / ".agents" / "skills" / "my-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: my-skill\n---\nbody")
    return tmp_path


def _skills_catalog(package_root: Path) -> list[SkillResource]:
    return [SkillResource(name="my-skill", path="/.agents/skills/my-skill/", source="local")]


class TestValidateLocalSkillRefs:
    def test_selective_compile_ignores_unresolved_skill_of_an_out_of_scope_agent(self, package_root: Path):
        wired = _make_wired({"healthy": _make_agent([]), "broken": _make_agent(skills=["my-skil"])})
        _validate_local_skill_refs(
            wired,
            _skills_catalog(package_root),
            package_root=package_root,
            workspace=package_root,
            agents_in_scope=frozenset({"healthy"}),
        )

    def test_selective_compile_still_fails_for_an_in_scope_agent(self, package_root: Path):
        wired = _make_wired({"broken": _make_agent(skills=["my-skil"])})
        with pytest.raises(CompilationError, match="not found"):
            _validate_local_skill_refs(
                wired,
                _skills_catalog(package_root),
                package_root=package_root,
                workspace=package_root,
                agents_in_scope=frozenset({"broken"}),
            )

    def test_valid_ref_passes(self, package_root: Path):
        agent = _make_agent(skills=[".agents/skills/my-skill"])
        wired = _make_wired({"agent": agent})
        _validate_local_skill_refs(
            wired, _skills_catalog(package_root), package_root=package_root, workspace=package_root
        )

    def test_ref_pointing_at_file_not_dir_raises(self, package_root: Path):
        agent = _make_agent(skills=[".agents/skills/my-skill/SKILL.md"])
        wired = _make_wired({"agent": agent})
        with pytest.raises(CompilationError, match="not found"):
            _validate_local_skill_refs(
                wired,
                _skills_catalog(package_root),
                package_root=package_root,
                workspace=package_root,
            )

    def test_unresolvable_ref_raises(self, package_root: Path):
        agent = _make_agent(skills=["my-skil"])
        wired = _make_wired({"agent": agent})
        with pytest.raises(CompilationError, match="not found"):
            _validate_local_skill_refs(
                wired,
                _skills_catalog(package_root),
                package_root=package_root,
                workspace=package_root,
            )

    def test_unresolvable_ref_hints_closest_match(self, package_root: Path):
        agent = _make_agent(skills=["my-skil"])
        wired = _make_wired({"agent": agent})
        with pytest.raises(CompilationError, match=r"Did you mean '/.agents/skills/my-skill'"):
            _validate_local_skill_refs(
                wired,
                _skills_catalog(package_root),
                package_root=package_root,
                workspace=package_root,
            )

    def test_typo_in_full_path_still_hints(self, package_root: Path):
        agent = _make_agent(skills=[".agents/skills/my-skil"])
        wired = _make_wired({"agent": agent})
        with pytest.raises(CompilationError, match=r"Did you mean '/.agents/skills/my-skill'"):
            _validate_local_skill_refs(
                wired,
                _skills_catalog(package_root),
                package_root=package_root,
                workspace=package_root,
            )

    def test_remote_ref_skipped(self, package_root: Path):
        agent = _make_agent(skills=["github(owner/repo/skills/my-skill@main)"])
        wired = _make_wired({"agent": agent})
        _validate_local_skill_refs(
            wired,
            _skills_catalog(package_root),
            package_root=package_root,
            workspace=package_root,
        )


class TestSkillNames:
    """``skills: [name]`` resolves against every ``paths.skills`` root."""

    @pytest.fixture
    def roots(self, package_root: Path) -> list[Path]:
        for rel in ("team/team-skill", "team/dup", "other/dup"):
            (package_root / rel).mkdir(parents=True)
            (package_root / rel / "SKILL.md").write_text("---\nname: x\n---\nbody")
        return [package_root / ".agents" / "skills", package_root / "team", package_root / "other"]

    def test_names_are_rewritten_to_paths_in_the_manifest(self, package_root: Path, roots: list[Path]):
        wired = _make_wired({"agent": _make_agent(skills=["my-skill", "team-skill", "/team/", "github(o/r/s@main)"])})
        _expand_skill_names(wired, skill_roots=roots, package_root=package_root, workspace=package_root)
        assert wired.agent_resources["agent"].skills == [
            "/.agents/skills/my-skill/",
            "/team/team-skill/",
            "/team/",
            "github(o/r/s@main)",
        ]
        _validate_local_skill_refs(
            wired, _skills_catalog(package_root), package_root=package_root, workspace=package_root, skill_roots=roots
        )

    def test_name_in_two_roots_is_an_error_naming_both(self, package_root: Path, roots: list[Path]):
        wired = _make_wired({"agent": _make_agent(skills=["dup"])})
        _expand_skill_names(wired, skill_roots=roots, package_root=package_root, workspace=package_root)
        assert wired.agent_resources["agent"].skills == ["dup"]
        with pytest.raises(
            CompilationError, match=r"'dup' matches more than one paths.skills root \(/team/dup/, /other/dup/\)"
        ):
            _validate_local_skill_refs(
                wired,
                _skills_catalog(package_root),
                package_root=package_root,
                workspace=package_root,
                skill_roots=roots,
            )
