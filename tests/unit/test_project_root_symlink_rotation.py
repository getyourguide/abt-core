"""Regression: project root must stay logical under git-sync symlink rotation.

git-sync (GITSYNC_LINK=repo) exposes the checkout as a stable symlink that it
atomically repoints to a fresh worktree on each new commit, garbage-collecting
the old one. If abt canonicalizes the root with ``.resolve()`` it pins every
cached path to the startup worktree and ENOENTs after the first rotation.
Using ``.absolute()`` keeps the logical symlink prefix so each filesystem
access follows the live link.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from abt.project import ProjectContext
from abt.project_root import resolve_project_root
from abt.runtime.base import get_contracts_dir, get_project_root, get_providers_dir, get_tools_dir
from abt.runtime_context import activate_project


def _make_worktree(parent: Path, name: str) -> Path:
    wt = parent / name
    (wt / "agents").mkdir(parents=True)
    (wt / "abt.yaml").write_text("paths:\n  agents: agents\n", encoding="utf-8")
    return wt


def test_agent_build_tool_bootstrap_keeps_project_root_logical(tmp_path: Path) -> None:
    """A prior fix landed in ``resolve_agent_workspace_dir``/``resolve_package_root`` etc.,
    but ``AgentBuildTool.__init__`` and ``run_manifest_workflow`` each re-resolved
    *project_root* to a physical path of their own **before** those helpers (and
    ``ProjectContext.apply_env``) ever saw it — silently undoing the fix at its own
    bootstrap choke point, for every dispatch (Copilot review on PR #379).
    """
    from abt import AgentBuildTool
    from abt.artifacts import compile_manifest

    wt = _make_worktree(tmp_path, "wt_a")
    (wt / "agents" / "demo.md").write_text(
        "---\nname: demo\ndescription: Demo agent\n---\n\nYou are a test agent.\n", encoding="utf-8"
    )
    (wt / "profiles.yaml").write_text(
        "default:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      type: bedrock\n"
        "      model_id: eu.anthropic.claude-sonnet-4-20250514-v1:0\n"
        "      region: eu-central-1\n",
        encoding="utf-8",
    )
    link = tmp_path / "repo"
    link.symlink_to(wt, target_is_directory=True)

    manifest = compile_manifest(link)
    factory = AgentBuildTool(project_root=link, manifest=manifest)

    assert factory.context.project_root == link.absolute()
    assert factory.context.tools_dir == (link / "tools").absolute()
    assert factory.context.agents_dir == (link / "agents").absolute()


def test_packages_base_dir_stays_logical_through_symlink(tmp_path: Path) -> None:
    """``packages_base_dir()`` must not call ``project_root.resolve()``: that collapses the symlink before
    any downstream ``logical_normpath`` wrapping (e.g. in ``skills/paths.py``) runs, breaking the
    ``.packages/`` skill/tool/provider paths.
    """
    from abt.packages.discovery import packages_base_dir

    wt = _make_worktree(tmp_path, "wt_a")
    link = tmp_path / "repo"
    link.symlink_to(wt, target_is_directory=True)

    assert packages_base_dir(link) == link.absolute() / ".abt_packages"


def test_run_results_dir_from_workspace_stays_logical_through_symlink(tmp_path: Path) -> None:
    """``run_results_dir_from_workspace()`` must not call ``.resolve()``; its result
    is cached once by both dispatch bootstrap call sites (``coordinator.py``'s
    ``_prepare_run_state`` and ``workflow_phase.py``'s ``run_manifest_workflow``) and reused for
    the whole dispatch, so resolving here froze the run's ``run_results_dir`` onto whichever
    worktree was live at bootstrap time.
    """
    from abt.infra.io.workspace import run_results_dir_from_workspace

    wt = _make_worktree(tmp_path, "wt_a")
    link = tmp_path / "repo"
    link.symlink_to(wt, target_is_directory=True)

    assert run_results_dir_from_workspace(link) == link.absolute() / "target" / "run_results"


def test_workspace_dir_from_run_results_dir_stays_logical_through_symlink(tmp_path: Path) -> None:
    """The reverse mapping must not call ``.resolve()``; its result feeds
    ``PreparedWorkspace.workspace_dir``, cached for the life of a (potentially long-running)
    node — resolving would freeze it too."""
    from abt.infra.io.workspace import workspace_dir_from_run_results_dir

    wt = _make_worktree(tmp_path, "wt_a")
    link = tmp_path / "repo"
    link.symlink_to(wt, target_is_directory=True)

    run_results_dir = link / "target" / "run_results"
    assert workspace_dir_from_run_results_dir(run_results_dir) == link.absolute()


def test_root_paths_survive_symlink_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = _make_worktree(tmp_path, "wt_a")
    link = tmp_path / "repo"
    link.symlink_to(a, target_is_directory=True)

    # Resolve identity is logical (keeps the symlink prefix), not physical.
    root = resolve_project_root(str(link))
    assert root == link.absolute()
    assert os.path.basename(str(root)) == "repo"

    ctx = ProjectContext.from_root(root)
    assert ctx.agents_dir == (link / "agents").absolute()
    assert ctx.agents_dir.is_dir()

    activate_project(link, profile={"model_id": "bedrock_converse:x"})
    monkeypatch.setenv("ABT_PROJECT_ROOT", os.environ["ABT_PROJECT_ROOT"])
    assert get_project_root() == link.absolute()

    # Rotate: new worktree, atomically repoint symlink, delete the old one.
    b = _make_worktree(tmp_path, "wt_b")
    link.unlink()
    link.symlink_to(b, target_is_directory=True)
    import shutil

    shutil.rmtree(a)

    # Cached logical paths still resolve through the live symlink — no ENOENT.
    assert get_project_root().is_dir()
    assert ProjectContext.from_root(get_project_root()).agents_dir.is_dir()
    assert (get_project_root() / "abt.yaml").read_text(encoding="utf-8")


def test_sibling_dir_helpers_survive_symlink_rotation_mid_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long-running agent turn (many minutes) can span several git-sync rotation
    cycles (every ~30s in production). ``get_tools_dir``/``get_contracts_dir``/
    ``get_providers_dir`` must not call ``.resolve()`` *again* on the ``ABT_TOOLS_DIR``/
    ``ABT_CONTRACTS_DIR``/``ABT_PROVIDERS_DIR`` env vars that :meth:`ProjectContext.apply_env`
    already publishes as logical (``.absolute()``) symlink-preserving paths — re-resolving
    them would collapse the symlink and freeze onto whichever worktree was live at the *first*
    call, unlike ``get_project_root()``'s already-safe ``.absolute()``. A later call (e.g.
    checkpoint-backend discovery for a downstream workflow node) would then silently see an
    empty/missing directory once that worktree was pruned, even though the live symlink
    target has the same project-local plugin/tool in a fresh worktree.

    Sets the env vars directly (mirroring ``apply_env``'s output) rather than going through
    ``activate_project``, to isolate this from unrelated cross-test env-var leakage.
    """
    a = _make_worktree(tmp_path, "wt_a")
    (a / "providers").mkdir()
    (a / "providers" / "custom_backend.py").write_text("BACKEND = 1\n", encoding="utf-8")
    (a / "tools").mkdir()
    (a / "contracts").mkdir()
    link = tmp_path / "repo"
    link.symlink_to(a, target_is_directory=True)

    monkeypatch.setenv("ABT_PROJECT_ROOT", str(link.absolute()))
    monkeypatch.setenv("ABT_TOOLS_DIR", str((link / "tools").absolute()))
    monkeypatch.setenv("ABT_CONTRACTS_DIR", str((link / "contracts").absolute()))
    monkeypatch.setenv("ABT_PROVIDERS_DIR", str((link / "providers").absolute()))

    # Retain these specific ``Path`` objects (not just the helpers) — the point of the
    # regression is that a value obtained *before* rotation must still work *after* it,
    # since a single long dispatch calls these helpers many times across the same run.
    tools_before = get_tools_dir()
    contracts_before = get_contracts_dir()
    providers_before = get_providers_dir()
    assert tools_before == (link / "tools").absolute()
    assert contracts_before == (link / "contracts").absolute()
    assert providers_before == (link / "providers").absolute()
    assert (providers_before / "custom_backend.py").is_file()

    # Rotate: new worktree with the same project-local layout, atomically repoint, prune old.
    b = _make_worktree(tmp_path, "wt_b")
    (b / "providers").mkdir()
    (b / "providers" / "custom_backend.py").write_text("BACKEND = 2\n", encoding="utf-8")
    (b / "tools").mkdir()
    (b / "contracts").mkdir()
    link.unlink()
    link.symlink_to(b, target_is_directory=True)
    import shutil

    shutil.rmtree(a)

    # The *same* pre-rotation Path objects must still resolve through the live symlink
    # instead of raising/going missing because they froze onto the now-pruned worktree.
    assert tools_before.is_dir()
    assert contracts_before.is_dir()
    assert providers_before.is_dir()
    assert (providers_before / "custom_backend.py").read_text(encoding="utf-8") == "BACKEND = 2\n"

    # Fresh calls (as real dispatch also does per node) must agree.
    assert get_tools_dir() == tools_before
    assert get_contracts_dir() == contracts_before
    assert get_providers_dir() == providers_before


def test_compile_through_symlink_survives_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compile must not mix a physical root with logical ProjectContext dirs.

    Regression guard for ``relative_to`` raising "not in the subpath of" if the
    compile workflow re-resolves project_root to the physical worktree while
    ProjectContext paths stay logical.
    """
    from abt.artifacts import compile_manifest

    def make_project(name: str) -> Path:
        wt = tmp_path / name
        (wt / "agents").mkdir(parents=True)
        (wt / "prompts").mkdir()
        (wt / "abt.yaml").write_text("paths:\n  agents: agents\n  prompts: prompts\n", encoding="utf-8")
        (wt / "agents" / "hello.md").write_text(
            "---\ndescription: smoke agent\ntools: []\n---\nHi.\n", encoding="utf-8"
        )
        (wt / "prompts" / "greet.md").write_text("Hello there.\n", encoding="utf-8")
        return wt

    a = make_project("wt_a")
    link = tmp_path / "repo"
    link.symlink_to(a, target_is_directory=True)
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(link.absolute()))

    m0 = compile_manifest(link.absolute(), use_partial_parse=False)
    assert "hello" in {n.split(".")[-1] for n in m0.agents}

    # git-sync rotation.
    b = make_project("wt_b")
    link.unlink()
    link.symlink_to(b, target_is_directory=True)
    import shutil

    shutil.rmtree(a)

    m1 = compile_manifest(link.absolute(), use_partial_parse=False)
    assert "hello" in {n.split(".")[-1] for n in m1.agents}


def test_abtignore_applies_through_symlinked_root(tmp_path: Path) -> None:
    """`.abtignore` filtering must not silently no-op when the root is a symlink.

    filter_discovered_paths resolved the root to the physical worktree while
    discovery passed logical paths, so relative_to fell into the except branch
    and every file slipped through unfiltered.
    """
    from abt.infra.ignore import filter_discovered_paths

    phys = tmp_path / "wt_a"
    (phys / "agents").mkdir(parents=True)
    (phys / ".abtignore").write_text("*_ignored.md\n", encoding="utf-8")
    keep = phys / "agents" / "keep.md"
    drop = phys / "agents" / "thing_ignored.md"
    keep.write_text("x", encoding="utf-8")
    drop.write_text("x", encoding="utf-8")

    link = tmp_path / "repo"
    link.symlink_to(phys, target_is_directory=True)

    # Discovery passes logical paths (under the symlink) + the logical root.
    logical_paths = sorted((link / "agents").rglob("*.md"))
    filtered = filter_discovered_paths(logical_paths, link.absolute())

    names = {p.name for p in filtered}
    assert "keep.md" in names
    assert "thing_ignored.md" not in names
