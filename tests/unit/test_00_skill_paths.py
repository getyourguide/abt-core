"""Skill path normalisation and the skill-filtering backend."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

from deepagents.backends import CompositeBackend, StateBackend
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import _supports_delete
from deepagents.middleware.filesystem import FilesystemMiddleware, FilesystemState
from deepagents.middleware.skills import SkillsMiddleware

from abt.skills import (
    SkillFilteringCompositeBackend,
    expand_skill_name,
    filter_skill_dir_paths_by_allowlist,
    normalize_skill_source_virtual,
    normalize_skill_sources,
    skill_name_matches,
    virtual_skill_path_to_disk,
)


def test_normalize_skill_source_virtual_trailing_slash():
    assert normalize_skill_source_virtual("/.agents/skills") == "/.agents/skills/"
    assert normalize_skill_source_virtual("external/foo") == "/external/foo/"


def test_virtual_skill_path_to_disk_packages_skills(tmp_path: Path):
    skills = tmp_path / ".abt_packages" / "my_pkg" / "skills" / "s1"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("---\nname: s1\ndescription: x\n---\n", encoding="utf-8")
    got = virtual_skill_path_to_disk(
        "/.packages/my_pkg/skills/s1",
        package_root=tmp_path,
        run_results_dir=tmp_path / "ws",
    )
    assert got == skills


def test_virtual_skill_path_to_disk_packages_skills_root(tmp_path: Path):
    """The root a package leaf pick normalises to must resolve too."""
    (tmp_path / ".abt_packages" / "my_pkg" / "skills").mkdir(parents=True)
    for virt in ("/.packages/my_pkg/skills", "/.packages/my_pkg/skills/"):
        got = virtual_skill_path_to_disk(virt, package_root=tmp_path, run_results_dir=tmp_path / "ws")
        assert got == tmp_path / ".abt_packages" / "my_pkg" / "skills"
    assert virtual_skill_path_to_disk("/.packages/my_pkg", package_root=tmp_path, run_results_dir=tmp_path) is None


def test_virtual_skill_path_to_disk_packages_skills_env_override(monkeypatch, tmp_path: Path):
    # Package skills resolve from ABT_PACKAGES_DIR when set, even though the
    # project root (a rotated git-sync worktree) has no local .abt_packages.
    store = tmp_path / "store"
    skills = store / "my_pkg" / "skills" / "s1"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("---\nname: s1\ndescription: x\n---\n", encoding="utf-8")
    monkeypatch.setenv("ABT_PACKAGES_DIR", str(store))
    got = virtual_skill_path_to_disk(
        "/.packages/my_pkg/skills/s1",
        package_root=tmp_path / "rotated-worktree",
        run_results_dir=tmp_path / "ws",
    )
    assert got == skills


def test_virtual_skill_path_to_disk_packages_traversal_returns_none(tmp_path: Path):
    base = tmp_path / ".abt_packages" / "my_pkg" / "skills"
    base.mkdir(parents=True)
    evil = tmp_path / "evil"
    evil.mkdir()
    got = virtual_skill_path_to_disk(
        "/.packages/my_pkg/skills/../../../evil",
        package_root=tmp_path,
        run_results_dir=tmp_path / "ws",
    )
    assert got is None


def test_virtual_skill_path_to_disk_packages_symlink_escape_returns_none(tmp_path: Path):
    """A skill path that is lexically contained (no ``..``) but physically escapes the
    package's ``skills`` root via a symlink must be rejected (Copilot review on PR #379:
    ``_escapes_root_via_symlink`` had no regression test)."""
    base = tmp_path / ".abt_packages" / "my_pkg" / "skills"
    base.mkdir(parents=True)
    evil = tmp_path / "evil"
    evil.mkdir()
    (base / "escape_link").symlink_to(evil, target_is_directory=True)

    got = virtual_skill_path_to_disk(
        "/.packages/my_pkg/skills/escape_link",
        package_root=tmp_path,
        run_results_dir=tmp_path / "ws",
    )
    assert got is None


def test_virtual_skill_path_to_disk_agents_and_external(tmp_path: Path):
    (tmp_path / ".agents" / "skills" / "a").mkdir(parents=True)
    (tmp_path / "external" / "sub" / ".claude" / "skills").mkdir(parents=True)
    assert (
        virtual_skill_path_to_disk(
            "/.agents/skills/a",
            package_root=tmp_path,
            run_results_dir=tmp_path / "ws",
        )
        == tmp_path / ".agents" / "skills" / "a"
    )
    assert (
        virtual_skill_path_to_disk(
            "/external/sub/.claude/skills",
            package_root=tmp_path,
            run_results_dir=tmp_path / "ws",
        )
        == tmp_path / "external" / "sub" / ".claude" / "skills"
    )


def test_leaf_skill_expands_to_parent_with_allowlist(tmp_path: Path):
    pkg = tmp_path / "repo"
    skill_dir = pkg / ".agents" / "skills" / "only-one"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: only-one\ndescription: test\n---\n\n# X\n",
        encoding="utf-8",
    )
    other = pkg / ".agents" / "skills" / "other"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text(
        "---\nname: other\ndescription: y\n---\n\n# Y\n",
        encoding="utf-8",
    )

    sources, allow = normalize_skill_sources(
        ["/.agents/skills/only-one"],
        package_root=pkg,
        run_results_dir=tmp_path / "ws",
    )
    assert sources == ["/.agents/skills/"]
    assert allow == {"/.agents/skills/": frozenset({"only-one"})}


def test_parent_skill_root_no_allowlist(tmp_path: Path):
    pkg = tmp_path / "repo"
    root = pkg / "external" / "mod" / ".claude" / "skills"
    for name in ("aa", "bb"):
        d = root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: d\n---\n",
            encoding="utf-8",
        )

    sources, allow = normalize_skill_sources(
        ["/external/mod/.claude/skills"],
        package_root=pkg,
        run_results_dir=tmp_path / "ws",
    )
    assert sources == ["/external/mod/.claude/skills/"]
    assert allow is None


def test_full_parent_wins_over_leaf_same_tree(tmp_path: Path):
    pkg = tmp_path / "repo"
    root = pkg / ".agents" / "skills"
    for name in ("a", "b"):
        d = root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: x\n---\n",
            encoding="utf-8",
        )

    sources, allow = normalize_skill_sources(
        ["/.agents/skills/a", "/.agents/skills/"],
        package_root=pkg,
        run_results_dir=tmp_path / "ws",
    )
    assert sources == ["/.agents/skills/"]
    assert allow is None


def test_mixed_parent_and_leaf_different_trees(tmp_path: Path):
    pkg = tmp_path / "repo"
    s1 = pkg / "external" / "p1" / "skills" / "s1"
    s1.mkdir(parents=True)
    (s1 / "SKILL.md").write_text("---\nname: s1\ndescription: one\n---\n", encoding="utf-8")
    r2 = pkg / "external" / "p2" / "skills"
    for n in ("x", "y"):
        d = r2 / n
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {n}\ndescription: z\n---\n", encoding="utf-8")

    sources, allow = normalize_skill_sources(
        ["/external/p1/skills/s1", "/external/p2/skills"],
        package_root=pkg,
        run_results_dir=tmp_path / "ws",
    )
    assert set(sources) == {"/external/p1/skills/", "/external/p2/skills/"}
    assert allow == {"/external/p1/skills/": frozenset({"s1"})}


def test_filter_skill_dir_paths_by_allowlist():
    dirs = ["/root/a", "/root/b"]
    assert filter_skill_dir_paths_by_allowlist("/root/", dirs, {"/root/": frozenset({"a"})}) == ["/root/a"]
    assert filter_skill_dir_paths_by_allowlist("/root/", dirs, None) == dirs


def test_invalid_skill_path_prefix_is_skipped(tmp_path: Path):
    sources, allow = normalize_skill_sources(
        ["/tmp/skills"],
        package_root=tmp_path,
        run_results_dir=tmp_path / "ws",
    )
    assert sources == []
    assert allow is None


def test_missing_skill_path_is_skipped(tmp_path: Path):
    sources, allow = normalize_skill_sources(
        ["/.agents/skills/does-not-exist"],
        package_root=tmp_path,
        run_results_dir=tmp_path / "ws",
    )
    assert sources == []
    assert allow is None


def _skills_backend(tmp_path: Path, allowmap: dict[str, frozenset[str]] | None) -> SkillFilteringCompositeBackend:
    """Real deepagents backends: skills on disk under ``/skills/``, ephemeral state elsewhere."""
    root = tmp_path / "skills"
    for name, allowed_tools in (("keep", "  - ls\n  - read_file\n"), ("other", None)):
        (root / name).mkdir(parents=True)
        tools = f"allowed-tools:\n{allowed_tools}" if allowed_tools else ""
        (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} skill\n{tools}---\n\nBody\n")
    (root / "README.md").write_text("not a skill")
    return SkillFilteringCompositeBackend(
        default=StateBackend(),
        routes={"/skills/": FilesystemBackend(root_dir=str(root), virtual_mode=True)},
        skill_allowmap=allowmap,
    )


def _paths(result) -> set[str]:
    assert result.error is None
    return {e["path"] for e in result.entries}


def test_skill_filtering_backend_is_a_composite_backend_for_deepagents_probes(tmp_path: Path):
    """deepagents probes backends by type; a proxy here dropped the ``files`` state channel."""
    backend = _skills_backend(tmp_path, allowmap=None)
    assert isinstance(backend, CompositeBackend)
    schema = FilesystemMiddleware(backend=backend).state_schema
    assert FilesystemState.__annotations__.keys() <= schema.__annotations__.keys()


def test_skill_filtering_backend_supports_delete_class_level_probe(tmp_path: Path):
    """deepagents probes delete support via ``type(backend).delete``."""
    backend = _skills_backend(tmp_path, allowmap=None)
    assert _supports_delete(backend) is True
    assert backend.delete("/skills/README.md").error is None
    assert not (tmp_path / "skills" / "README.md").exists()


def test_skill_filtering_backend_normalises_ls_path(tmp_path: Path):
    backend = _skills_backend(tmp_path, allowmap={"/skills/": frozenset({"keep"})})
    assert _paths(backend.ls("/skills")) == {"/skills/keep/", "/skills/README.md"}


def test_skill_filtering_backend_passes_errors_through(tmp_path: Path):
    backend = _skills_backend(tmp_path, allowmap={"/skills/": frozenset({"keep"})})
    assert backend.ls("/skills/missing/").error is not None


def test_skill_filtering_backend_filters_ls_and_als(tmp_path: Path):
    backend = _skills_backend(tmp_path, allowmap={"/skills/": frozenset({"keep"})})
    expected = {"/skills/keep/", "/skills/README.md"}
    assert _paths(backend.ls("/skills/")) == expected
    assert _paths(asyncio.run(backend.als("/skills/"))) == expected


def test_skill_filtering_backend_without_allowmap_returns_all(tmp_path: Path):
    backend = _skills_backend(tmp_path, allowmap=None)
    assert _paths(backend.ls("/skills/")) == {"/skills/keep/", "/skills/other/", "/skills/README.md"}


def test_skill_filtering_backend_normalises_allowmap_keys(tmp_path: Path):
    backend = _skills_backend(tmp_path, allowmap={"skills": frozenset({"keep"})})
    assert backend.skill_allowmap == {"/skills/": frozenset({"keep"})}
    assert _paths(backend.ls("/skills/")) == {"/skills/keep/", "/skills/README.md"}


def test_skill_filtering_backend_leaves_unlisted_roots_alone(tmp_path: Path):
    backend = _skills_backend(tmp_path, allowmap={"/elsewhere/": frozenset({"x"})})
    assert _paths(backend.ls("/skills/")) == {"/skills/keep/", "/skills/other/", "/skills/README.md"}


def test_skills_middleware_discovers_only_allowlisted_skills(tmp_path: Path):
    """Through deepagents' own SkillsMiddleware, not a fake of its backend protocol."""
    backend = _skills_backend(tmp_path, allowmap={"/skills/": frozenset({"keep"})})
    update = SkillsMiddleware(backend=backend, sources=["/skills/"]).before_agent({}, MagicMock(), {})
    assert [s["name"] for s in update["skills_metadata"]] == ["keep"]
    # deepagents parses list-valued ``allowed-tools`` itself; abt must not rewrite it.
    assert update["skills_metadata"][0]["allowed_tools"] == ["ls", "read_file"]


def _named_skills(tmp_path: Path) -> list[Path]:
    for rel in (".agents/skills/a", "team/b", "team/nested/c", "other/b"):
        (tmp_path / rel).mkdir(parents=True)
        (tmp_path / rel / "SKILL.md").write_text("---\nname: x\n---\n")
    (tmp_path / "team" / "not-a-skill").mkdir()
    return [tmp_path / ".agents" / "skills", tmp_path / "team", tmp_path / "other", tmp_path.parent / "outside"]


def test_skill_name_matches_searches_roots_in_order(tmp_path: Path):
    roots = _named_skills(tmp_path)
    assert skill_name_matches("a", skill_roots=roots, package_root=tmp_path) == ["/.agents/skills/a/"]
    assert skill_name_matches("b", skill_roots=roots, package_root=tmp_path) == ["/team/b/", "/other/b/"]
    # Immediate children only, like deepagents discovery; dirs without SKILL.md aren't skills.
    assert skill_name_matches("c", skill_roots=roots, package_root=tmp_path) == []
    assert skill_name_matches("not-a-skill", skill_roots=roots, package_root=tmp_path) == []


def test_skill_name_matches_root_at_project_root(tmp_path: Path):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "SKILL.md").write_text("---\nname: s\n---\n")
    assert skill_name_matches("s", skill_roots=[tmp_path], package_root=tmp_path) == ["/s/"]


def test_expand_skill_name(tmp_path: Path):
    roots = _named_skills(tmp_path)

    def expand(entry: str) -> str:
        return expand_skill_name(entry, skill_roots=roots, package_root=tmp_path, run_results_dir=tmp_path / "rr")

    assert expand("a") == "/.agents/skills/a/"
    assert expand(" a/ ") == "/.agents/skills/a/"
    # An entry that already resolves as a path keeps its meaning (here: the whole ``team`` root).
    assert expand("team") == "team"
    # Ambiguous or unknown names, and anything that isn't a bare name, are left for the caller.
    for entry in ("b", "missing", "/.agents/skills/a", "team/b", ".hidden", "github(o/r/s@main)", ""):
        assert expand(entry) == entry
