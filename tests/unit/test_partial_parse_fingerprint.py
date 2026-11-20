"""Unit tests for the compile-cache fingerprint walk in ``abt.artifacts.partial_parse``."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from abt.artifacts.partial_parse import (
    _describe_file_changes,
    compute_compile_fingerprint,
    partial_parse_paths,
    write_cached_manifest,
)
from abt.project import ProjectContext


def _empty_ctx(root: Path, *, agents_dir: Path | None = None) -> ProjectContext:
    """Minimal ProjectContext pointing unused dirs at nonexistent paths."""
    unused = root / "__unused__"
    return ProjectContext(
        project_root=root,
        workspace=root,
        logs_dir=unused,
        run_results_dir=unused,
        agents_dir=agents_dir if agents_dir is not None else (root / "agents"),
        few_shots_dir=unused,
        tools_dir=unused,
        mcps_dir=unused,
        skills_dirs=[],
        external_dir=unused,
        tests_dir=unused,
        prompts_dir=unused,
        sources_dir=unused,
        exposures_dir=unused,
        retrievers_dir=unused,
        transformers_dir=unused,
        triggers_dir=unused,
        providers_dir=unused,
        contracts_dir=unused,
        handlers_dir=unused,
        workflows_dir=unused,
        macros_dirs=[],
    )


def _fingerprint(root: Path, ctx: ProjectContext) -> str:
    return compute_compile_fingerprint(
        root,
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=True,
        enrich_for_docs=False,
        project_ctx=ctx,
    )


def test_fingerprint_changes_when_symlinked_agent_file_target_changes(tmp_path: Path) -> None:
    """Regression: a symlinked agent .md file's target content must contribute to
    the fingerprint. Discovery follows such symlinks (a supported layout — see
    "git-sync symlink rotation" in discovery.py); the fingerprint walk must too,
    or edits behind the symlink never invalidate the cache.
    """
    project_root = tmp_path / "proj"
    (project_root / "agents").mkdir(parents=True)
    real_target = tmp_path / "shared" / "real_agent.md"
    real_target.parent.mkdir(parents=True)
    real_target.write_text("version 1")
    (project_root / "agents" / "linked.md").symlink_to(real_target)

    ctx = _empty_ctx(project_root)
    fp1 = _fingerprint(project_root, ctx)

    real_target.write_text("version 2 - changed")
    fp2 = _fingerprint(project_root, ctx)

    assert fp1 != fp2


def test_fingerprint_includes_paths_override_outside_project_root(tmp_path: Path) -> None:
    """Regression: `paths.agents` pointing outside project_root (a normal monorepo
    pattern, e.g. `agents: ../shared-agents`) must still contribute to the
    fingerprint instead of being silently skipped.
    """
    project_root = tmp_path / "proj"
    project_root.mkdir(parents=True)
    external_agents = tmp_path / "shared-agents"
    external_agents.mkdir()
    (external_agents / "foo.md").write_text("version 1")

    ctx = _empty_ctx(project_root, agents_dir=external_agents)
    fp1 = _fingerprint(project_root, ctx)

    (external_agents / "foo.md").write_text("version 2 - changed")
    fp2 = _fingerprint(project_root, ctx)

    assert fp1 != fp2


def test_fingerprint_does_not_recurse_into_symlinked_directory(tmp_path: Path) -> None:
    """A symlinked *directory* is not recursed into (matches Path.rglob semantics,
    avoiding symlink cycles) — only symlinked files are followed.
    """
    project_root = tmp_path / "proj"
    (project_root / "agents").mkdir(parents=True)
    real_dir = tmp_path / "shared_dir"
    real_dir.mkdir()
    (real_dir / "nested.md").write_text("nested content")
    (project_root / "agents" / "linked_dir").symlink_to(real_dir, target_is_directory=True)

    ctx = _empty_ctx(project_root)
    fp1 = _fingerprint(project_root, ctx)

    (real_dir / "nested.md").write_text("nested content - changed")
    fp2 = _fingerprint(project_root, ctx)

    assert fp1 == fp2


def test_fingerprint_changes_when_retriever_transformer_or_trigger_file_changes(tmp_path: Path) -> None:
    """Regression: a referenced
    resource's content must participate in the compile fingerprint, or editing
    ``retrievers/x.yaml`` (etc.) would never invalidate a stale cached manifest.
    """
    project_root = tmp_path / "proj"
    (project_root / "agents").mkdir(parents=True)
    retrievers_dir = project_root / "retrievers"
    transformers_dir = project_root / "transformers"
    triggers_dir = project_root / "triggers"
    retrievers_dir.mkdir()
    transformers_dir.mkdir()
    triggers_dir.mkdir()
    (retrievers_dir / "demo.yaml").write_text("name: demo\ntype: local_grep\n")
    (transformers_dir / "demo.yaml").write_text("name: demo\ntype: word_replace\n")
    (triggers_dir / "demo.yaml").write_text("name: demo\ntype: cron\n")

    unused = project_root / "__unused__"
    ctx = ProjectContext(
        project_root=project_root,
        workspace=project_root,
        logs_dir=unused,
        run_results_dir=unused,
        agents_dir=project_root / "agents",
        few_shots_dir=unused,
        tools_dir=unused,
        mcps_dir=unused,
        skills_dirs=[],
        external_dir=unused,
        tests_dir=unused,
        prompts_dir=unused,
        sources_dir=unused,
        exposures_dir=unused,
        retrievers_dir=retrievers_dir,
        transformers_dir=transformers_dir,
        triggers_dir=triggers_dir,
        providers_dir=unused,
        contracts_dir=unused,
        handlers_dir=unused,
        workflows_dir=unused,
        macros_dirs=[],
    )
    fp1 = _fingerprint(project_root, ctx)

    (retrievers_dir / "demo.yaml").write_text("name: demo\ntype: local_grep\nquery: changed\n")
    fp2 = _fingerprint(project_root, ctx)
    assert fp1 != fp2

    (transformers_dir / "demo.yaml").write_text("name: demo\ntype: word_replace\nconfig: {x: 1}\n")
    fp3 = _fingerprint(project_root, ctx)
    assert fp2 != fp3

    (triggers_dir / "demo.yaml").write_text("name: demo\ntype: cron\nenabled: true\n")
    fp4 = _fingerprint(project_root, ctx)
    assert fp3 != fp4


def _fake_manifest() -> MagicMock:
    manifest = MagicMock()
    manifest.model_dump.return_value = {}
    return manifest


def test_fingerprint_changes_when_monorepo_loom_registry_changes(tmp_path: Path) -> None:
    """Regression: ``abt_loom.yaml`` sits above the project (monorepo root) and decides which peer
    agents are injected, so an edit to it must invalidate the cache."""
    project_root = tmp_path / "monorepo" / "proj"
    (project_root / "agents").mkdir(parents=True)
    (project_root / "agents" / "a.md").write_text("agent")
    loom = tmp_path / "monorepo" / "abt_loom.yaml"
    loom.write_text("projects: []\n")
    ctx = _empty_ctx(project_root)

    before = _fingerprint(project_root, ctx)
    loom.write_text("projects: [] # edited\n")

    assert _fingerprint(project_root, ctx) != before


class TestWriteCachedManifestOutOfRootPaths:
    """Regression: a `paths:` override outside project_root (e.g. `agents:
    ../shared-agents`) must not crash cache writes, and its changes must still
    show up in the best-effort cache-miss diagnostic."""

    def test_write_cached_manifest_does_not_crash_on_out_of_root_paths(self, tmp_path: Path) -> None:
        project_root = tmp_path / "proj"
        project_root.mkdir(parents=True)
        external_agents = tmp_path / "shared-agents"
        external_agents.mkdir()
        (external_agents / "foo.md").write_text("v1")

        ctx = _empty_ctx(project_root, agents_dir=external_agents)

        # Pre-fix, this raised an uncaught ValueError from Path.relative_to()
        # for every file under an out-of-root `paths:` override.
        write_cached_manifest(
            project_root,
            project_root,
            context_key="ck1",
            manifest=_fake_manifest(),
            project_ctx=ctx,
        )

        _, meta_path = partial_parse_paths(project_root)
        import json

        meta = json.loads(meta_path.read_text())
        rel_keys = list(meta["files"].keys())
        assert any(k.startswith("..") and "foo.md" in k for k in rel_keys), rel_keys

    def test_describe_file_changes_reports_out_of_root_change(self, tmp_path: Path) -> None:
        project_root = tmp_path / "proj"
        project_root.mkdir(parents=True)
        external_agents = tmp_path / "shared-agents"
        external_agents.mkdir()
        (external_agents / "foo.md").write_text("v1")

        ctx = _empty_ctx(project_root, agents_dir=external_agents)
        write_cached_manifest(
            project_root,
            project_root,
            context_key="ck1",
            manifest=_fake_manifest(),
            project_ctx=ctx,
        )

        _, meta_path = partial_parse_paths(project_root)
        import json

        from abt.artifacts.partial_parse import _walk_and_hash_source_files

        old_files = json.loads(meta_path.read_text())["files"]

        (external_agents / "foo.md").write_text("v2 - changed")
        new_files = _walk_and_hash_source_files(project_root, project_ctx=ctx)
        hint = _describe_file_changes(old_files, new_files)
        assert "foo.md" in hint, hint

    def test_describe_file_changes_is_a_pure_dict_diff(self) -> None:
        """No disk I/O: an absolute-path key (e.g. from a hand-edited meta.json)
        is just a string key that does not round-trip through `root / rel`, so it cannot be used to stat/read an
        arbitrary path, since the function never touches the filesystem."""
        old_files = {"/etc/passwd": "deadbeef"}
        new_files = {}
        hint = _describe_file_changes(old_files, new_files)
        assert "/etc/passwd" in hint
        assert "deleted" in hint


def _checkout(root: Path, body: str) -> Path:
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "a.md").write_text(body, encoding="utf-8")
    (root / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    return root


def test_source_revision_names_the_content_not_the_location(tmp_path: Path) -> None:
    """Two worktrees of the same commit are one revision; any edited source file is another."""
    from abt.artifacts.partial_parse import source_revision

    first = _checkout(tmp_path / "rev1", "same")
    second = _checkout(tmp_path / "rev2", "same")
    edited = _checkout(tmp_path / "rev3", "different")

    assert source_revision(first) == source_revision(second)
    assert source_revision(first) != source_revision(edited)
    assert len(source_revision(first)) == 12


def test_source_revision_is_the_same_for_identical_checkouts_behind_a_repointed_link(tmp_path: Path) -> None:
    """git-sync serves every checkout through one symlink; the digest must not depend on which one it targets."""
    from abt.artifacts.partial_parse import source_revision

    _checkout(tmp_path / "rev1", "same")
    _checkout(tmp_path / "rev2", "same")
    _checkout(tmp_path / "rev3", "different")
    live = tmp_path / "live"
    seen = []
    for name in ("rev1", "rev2", "rev3"):
        live.unlink(missing_ok=True)
        live.symlink_to(name)
        seen.append(source_revision(live))

    assert seen[0] == seen[1] != seen[2]


def test_source_revision_ignores_bytecode_caches_written_by_importing_tools(tmp_path: Path) -> None:
    """The same commit must give the same id on every pod, whether or not that pod has imported its tools yet."""
    from abt.artifacts.partial_parse import source_revision

    imported = _checkout(tmp_path / "imported", "same")
    fresh = _checkout(tmp_path / "fresh", "same")
    for root, pyc in ((imported, b"compiled"), (fresh, None)):
        (root / "tools").mkdir()
        (root / "tools" / "t.py").write_text("x = 1\n", encoding="utf-8")
        if pyc is not None:
            (root / "tools" / "__pycache__").mkdir()
            (root / "tools" / "__pycache__" / "t.cpython-312.pyc").write_bytes(pyc)

    assert source_revision(imported) == source_revision(fresh)
