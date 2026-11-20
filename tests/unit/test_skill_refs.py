"""Unit tests for remote skill reference parsing and path resolution."""

from pathlib import Path

import pytest

from abt.skills.refs import RemoteSkillRef, parse_skill_entry, slug_from_ref


class TestParseSkillEntry:
    def test_local_path_passthrough(self):
        assert parse_skill_entry("/.agents/skills/my-skill/") == "/.agents/skills/my-skill/"

    def test_local_path_no_leading_slash(self):
        assert parse_skill_entry(".agents/skills/foo/") == ".agents/skills/foo/"

    def test_github_with_ref(self):
        result = parse_skill_entry("github(JuliusBrussee/caveman/skills/caveman/SKILL.md@main)")
        assert result == RemoteSkillRef(
            provider="github",
            repo="JuliusBrussee/caveman",
            path="skills/caveman/SKILL.md",
            ref="main",
        )

    def test_github_without_ref(self):
        result = parse_skill_entry("github(owner/repo/path/to/SKILL.md)")
        assert result == RemoteSkillRef(
            provider="github",
            repo="owner/repo",
            path="path/to/SKILL.md",
            ref=None,
        )

    def test_github_with_sha_ref(self):
        result = parse_skill_entry("github(org/repo/skills/x/SKILL.md@abc123def)")
        assert result == RemoteSkillRef(
            provider="github",
            repo="org/repo",
            path="skills/x/SKILL.md",
            ref="abc123def",
        )

    def test_github_with_tag_ref(self):
        result = parse_skill_entry("github(org/repo/skills/x/SKILL.md@v1.2.3)")
        assert result == RemoteSkillRef(
            provider="github",
            repo="org/repo",
            path="skills/x/SKILL.md",
            ref="v1.2.3",
        )

    def test_provider_case_insensitive(self):
        result = parse_skill_entry("GitHub(owner/repo/path/SKILL.md@main)")
        assert isinstance(result, RemoteSkillRef)
        assert result.provider == "github"

    def test_whitespace_stripped(self):
        result = parse_skill_entry("  github( owner/repo/path/SKILL.md@main )  ")
        assert isinstance(result, RemoteSkillRef)
        assert result.repo == "owner/repo"

    def test_too_few_path_segments_raises(self):
        with pytest.raises(ValueError, match="at least owner/repo/path"):
            parse_skill_entry("github(owner/repo)")

    def test_at_sign_in_path_uses_last_at(self):
        result = parse_skill_entry("github(owner/repo/path/@special/SKILL.md@main)")
        assert result == RemoteSkillRef(
            provider="github",
            repo="owner/repo",
            path="path/@special/SKILL.md",
            ref="main",
        )

    def test_empty_ref_after_at_treated_as_none(self):
        result = parse_skill_entry("github(owner/repo/path/SKILL.md@)")
        assert isinstance(result, RemoteSkillRef)
        assert result.ref is None

    def test_unknown_provider_parsed(self):
        result = parse_skill_entry("gitlab(org/repo/skills/x/SKILL.md@main)")
        assert isinstance(result, RemoteSkillRef)
        assert result.provider == "gitlab"


class TestVirtualSkillPathToDisk:
    def test_remote_path_resolves_to_target_skills(self, tmp_path: Path):
        from abt.skills.paths import virtual_skill_path_to_disk

        workspace = tmp_path / "project"
        workspace.mkdir()
        run_results = workspace / "target" / "run_results"
        run_results.mkdir(parents=True)

        disk = virtual_skill_path_to_disk(
            "/.remote/github/org--repo--caveman--main/",
            package_root=tmp_path / "other_package_root",
            run_results_dir=run_results,
        )
        assert disk == workspace / "target" / "skills" / "github" / "org--repo--caveman--main"

    def test_remote_empty_subpath_returns_none(self, tmp_path: Path):
        from abt.skills.paths import virtual_skill_path_to_disk

        disk = virtual_skill_path_to_disk(
            "/.remote/",
            package_root=tmp_path,
            run_results_dir=tmp_path / "target" / "run_results",
        )
        assert disk is None

    def test_local_custom_root_resolves_relative_to_package_root(self, tmp_path: Path):
        from abt.skills.paths import virtual_skill_path_to_disk

        disk = virtual_skill_path_to_disk(
            "/.skills/agents/my-skill/",
            package_root=tmp_path,
            run_results_dir=tmp_path / "target" / "run_results",
        )
        assert disk == tmp_path / ".skills" / "agents" / "my-skill"

    def test_local_default_agents_root_still_resolves(self, tmp_path: Path):
        from abt.skills.paths import virtual_skill_path_to_disk

        disk = virtual_skill_path_to_disk(
            "/.agents/skills/my-skill/",
            package_root=tmp_path,
            run_results_dir=tmp_path / "target" / "run_results",
        )
        assert disk == tmp_path / ".agents" / "skills" / "my-skill"

    def test_local_path_traversal_outside_package_root_returns_none(self, tmp_path: Path):
        from abt.skills.paths import virtual_skill_path_to_disk

        disk = virtual_skill_path_to_disk(
            "/../outside",
            package_root=tmp_path,
            run_results_dir=tmp_path / "target" / "run_results",
        )
        assert disk is None

    def test_bare_root_returns_none(self, tmp_path: Path):
        from abt.skills.paths import virtual_skill_path_to_disk

        disk = virtual_skill_path_to_disk(
            "/",
            package_root=tmp_path,
            run_results_dir=tmp_path / "target" / "run_results",
        )
        assert disk is None


class TestResolveSkillsRemoteMapping:
    def test_remote_ref_maps_to_virtual_path(self, tmp_path: Path):
        from abt.runtime.tooling_resolver import ToolingResolver

        slug = slug_from_ref(RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main"))
        # Create the materialized skill on disk so normalize_skill_sources finds it
        skill_dir = tmp_path / "target" / "skills" / "github" / slug
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: x\n---\nBody")

        run_results = tmp_path / "target" / "run_results"
        run_results.mkdir(parents=True)

        sources, allowlist = ToolingResolver.resolve_skills(
            ["github(org/repo/skills/x/SKILL.md@main)"],
            "test-agent",
            package_root=tmp_path,
            skill_run_results_dir=run_results,
        )
        assert "/.remote/github/" in sources
        assert allowlist is not None
        assert slug in allowlist.get("/.remote/github/", frozenset())
