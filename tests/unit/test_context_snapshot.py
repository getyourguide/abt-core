"""Tests for per-run context snapshot isolation."""

import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from abt.artifacts.context_workflow import _materialize_context_files
from abt.artifacts.models import ContextResource
from abt.infra.io.workspace import context_dir_lock
from abt.runtime.agent_backend import snapshot_context_for_run


@pytest.fixture()
def workspace_with_context(tmp_path: Path) -> Path:
    """Create a workspace with target/context/ populated."""
    ws = tmp_path / "project"
    ctx = ws / "target" / "context"
    (ctx / "local").mkdir(parents=True)
    (ctx / "local" / "doc.md").write_text("original content")
    (ctx / "confluence").mkdir(parents=True)
    (ctx / "confluence" / "page.md").write_text("confluence page")
    (ws / "target" / "run_results").mkdir(parents=True)
    return ws


def test_snapshot_copies_context_files(workspace_with_context: Path) -> None:
    run_dir = workspace_with_context / "target" / "run_results" / "run_test_1"
    run_dir.mkdir(parents=True)

    result = snapshot_context_for_run(run_dir)

    assert result is not None
    assert (result / "local" / "doc.md").read_text() == "original content"
    assert (result / "confluence" / "page.md").read_text() == "confluence page"


def test_snapshot_is_isolated_from_shared(workspace_with_context: Path) -> None:
    run_dir = workspace_with_context / "target" / "run_results" / "run_test_2"
    run_dir.mkdir(parents=True)

    result = snapshot_context_for_run(run_dir)
    assert result is not None

    shared = workspace_with_context / "target" / "context" / "local" / "doc.md"
    shared.write_text("MODIFIED AFTER SNAPSHOT")

    assert (result / "local" / "doc.md").read_text() == "original content"


def test_snapshot_returns_none_when_no_context(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    (ws / "target" / "run_results").mkdir(parents=True)
    run_dir = ws / "target" / "run_results" / "run_test_3"
    run_dir.mkdir(parents=True)

    result = snapshot_context_for_run(run_dir)

    assert result is None


def test_snapshot_returns_none_when_context_dir_empty(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    (ws / "target" / "context" / "local").mkdir(parents=True)
    run_dir = ws / "target" / "run_results" / "run_test_empty"
    run_dir.mkdir(parents=True)

    result = snapshot_context_for_run(run_dir)

    assert result is None
    assert not (run_dir / "_context").exists()


def test_snapshot_returns_none_when_context_dir_missing(tmp_path: Path) -> None:
    run_dir = tmp_path / "target" / "run_results" / "run_test_4"
    run_dir.mkdir(parents=True)

    result = snapshot_context_for_run(run_dir)

    assert result is None


def test_multiple_runs_get_independent_snapshots(workspace_with_context: Path) -> None:
    run_dir_a = workspace_with_context / "target" / "run_results" / "run_a"
    run_dir_b = workspace_with_context / "target" / "run_results" / "run_b"
    run_dir_a.mkdir(parents=True)
    run_dir_b.mkdir(parents=True)

    snap_a = snapshot_context_for_run(run_dir_a)
    assert snap_a is not None

    shared = workspace_with_context / "target" / "context" / "local" / "doc.md"
    shared.write_text("changed between runs")

    snap_b = snapshot_context_for_run(run_dir_b)
    assert snap_b is not None

    assert (snap_a / "local" / "doc.md").read_text() == "original content"
    assert (snap_b / "local" / "doc.md").read_text() == "changed between runs"


def test_snapshot_copies_while_holding_the_context_dir_lock(workspace_with_context: Path) -> None:
    """``target/context`` is rebuilt under the same lock, so a snapshot never sees it half-written."""
    run_dir = workspace_with_context / "target" / "run_results" / "run_locked"
    run_dir.mkdir(parents=True)
    held: list[bool] = []
    real_copytree = shutil.copytree

    def copytree(*args, **kwargs):
        held.append(context_dir_lock.locked())
        return real_copytree(*args, **kwargs)

    with patch("abt.runtime.agent_backend.shutil.copytree", side_effect=copytree):
        assert snapshot_context_for_run(run_dir) is not None

    assert held
    assert all(held)  # copytree recurses per subdirectory
    assert not context_dir_lock.locked()


def test_snapshot_waits_for_an_in_flight_rebuild_instead_of_reporting_no_context(
    workspace_with_context: Path,
) -> None:
    """Mid-rebuild, ``target/context`` is missing or empty; a snapshot must wait, not return ``None`` (an agent with no context)."""
    run_dir = workspace_with_context / "target" / "run_results" / "run_waits"
    run_dir.mkdir(parents=True)
    shared = workspace_with_context / "target" / "context"
    results: list[Path | None] = []
    snapshotter = threading.Thread(target=lambda: results.append(snapshot_context_for_run(run_dir)))

    with context_dir_lock:  # a rebuild is in flight: the old directory is gone, the new one not written yet
        shutil.rmtree(shared)
        snapshotter.start()
        snapshotter.join(timeout=0.3)
        assert snapshotter.is_alive()
        (shared / "local").mkdir(parents=True)
        (shared / "local" / "doc.md").write_text("rebuilt")
    snapshotter.join(timeout=10)

    assert results and results[0] is not None
    assert (results[0] / "local" / "doc.md").read_text() == "rebuilt"


def test_overlapping_runs_each_snapshot_the_whole_context(tmp_path: Path) -> None:
    """``abt watch`` runs materialize + snapshot per dispatch, concurrently, in one workspace."""
    ws = tmp_path / "project"
    res = [
        ContextResource(name=f"c{i}", provider="local", source=f"context/c{i}.md", content=f"body {i}", used_by=[])
        for i in range(6)
    ]
    expected = {f"c{i}.md" for i in range(6)}

    def dispatch(n: int) -> set[str]:
        _materialize_context_files(context_resources=res, workspace=ws, lazy=False)
        run_dir = ws / "target" / "run_results" / f"run_{n}"
        run_dir.mkdir(parents=True)
        snapshot = snapshot_context_for_run(run_dir)
        assert snapshot is not None
        return {p.name for p in (snapshot / "local").iterdir()}

    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = list(pool.map(dispatch, range(32)))

    assert snapshots == [expected] * 32


def _manifest_with_context(content: str):
    from conftest import stub_manifest

    manifest = stub_manifest(["a"])
    manifest.contexts = [ContextResource(name="who", provider="local", source="context/who.md", content=content)]
    return manifest


def test_snapshot_is_written_from_the_run_manifest_not_the_shared_dir(tmp_path: Path) -> None:
    """Dispatch B (other vars) rebuilt ``target/context/`` after run A compiled: A must still read its own."""
    from abt.artifacts.context_files import run_contexts_scope
    from abt.artifacts.context_workflow import materialize_context_from_manifest

    run_a, run_b = _manifest_with_context("requested by alice"), _manifest_with_context("requested by bob")
    materialize_context_from_manifest(run_a, tmp_path)
    materialize_context_from_manifest(run_b, tmp_path)  # shared dir now holds B's
    run_dir_a, run_dir_b = tmp_path / "target" / "run_results" / "a", tmp_path / "target" / "run_results" / "b"

    with run_contexts_scope(run_a):
        snap_a = snapshot_context_for_run(run_dir_a)
    with run_contexts_scope(run_b):
        snap_b = snapshot_context_for_run(run_dir_b)

    assert snap_a is not None
    assert snap_b is not None
    assert (snap_a / "local" / "who.md").read_text(encoding="utf-8") == "requested by alice"
    assert (snap_b / "local" / "who.md").read_text(encoding="utf-8") == "requested by bob"


def test_snapshot_without_run_contexts_is_none_even_when_the_shared_dir_has_files(tmp_path: Path) -> None:
    from conftest import stub_manifest

    from abt.artifacts.context_files import run_contexts_scope
    from abt.artifacts.context_workflow import materialize_context_from_manifest

    materialize_context_from_manifest(_manifest_with_context("stale"), tmp_path)

    with run_contexts_scope(stub_manifest(["a"])):  # this run's manifest has no contexts
        assert snapshot_context_for_run(tmp_path / "target" / "run_results" / "a") is None


def test_run_contexts_scope_restores_the_previous_binding() -> None:
    from abt.artifacts.context_files import current_run_contexts, run_contexts_scope

    with run_contexts_scope(_manifest_with_context("outer")):
        with run_contexts_scope(_manifest_with_context("inner")):
            assert [c.content for c in current_run_contexts.get() or ()] == ["inner"]
        assert [c.content for c in current_run_contexts.get() or ()] == ["outer"]
    assert current_run_contexts.get() is None


def test_snapshot_uses_the_manifest_of_the_active_project_runtime(tmp_path: Path) -> None:
    """``AgentBuildTool.run_by_name`` (SDK, API, ``abt run``) binds its runtime, which carries the compiled manifest."""
    from abt.artifacts.context_workflow import materialize_context_from_manifest
    from abt.runtime.project_runtime import ProjectRuntime, project_runtime_var

    run_a, run_b = _manifest_with_context("requested by alice"), _manifest_with_context("requested by bob")
    materialize_context_from_manifest(run_b, tmp_path)  # a concurrent compile left the shared dir on B

    token = project_runtime_var.set(ProjectRuntime(manifest=run_a))
    try:
        snap = snapshot_context_for_run(tmp_path / "target" / "run_results" / "a")
    finally:
        project_runtime_var.reset(token)

    assert snap is not None
    assert (snap / "local" / "who.md").read_text(encoding="utf-8") == "requested by alice"


def test_explicitly_bound_contexts_win_over_the_project_runtime(tmp_path: Path) -> None:
    from abt.artifacts.context_files import run_contexts_scope
    from abt.runtime.project_runtime import ProjectRuntime, project_runtime_var

    token = project_runtime_var.set(ProjectRuntime(manifest=_manifest_with_context("from the runtime")))
    try:
        with run_contexts_scope(_manifest_with_context("from the dispatch")):
            snap = snapshot_context_for_run(tmp_path / "target" / "run_results" / "a")
    finally:
        project_runtime_var.reset(token)

    assert snap is not None
    assert (snap / "local" / "who.md").read_text(encoding="utf-8") == "from the dispatch"


def test_snapshot_without_any_manifest_still_copies_the_shared_dir(workspace_with_context: Path) -> None:
    run_dir = workspace_with_context / "target" / "run_results" / "run_unbound"

    snap = snapshot_context_for_run(run_dir)

    assert snap is not None
    assert (snap / "local" / "doc.md").read_text() == "original content"
