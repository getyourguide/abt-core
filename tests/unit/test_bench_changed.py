"""``abt bench --changed-only``: which benchmarks are skipped because nothing they use changed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from abt.bench import changed
from abt.bench.models import Benchmark


def _manifest(agents: dict[str, tuple[str, list[str]]], workflows: dict[str, str]) -> SimpleNamespace:
    """``agents``: name -> (source_path, agents it activates); ``workflows``: name -> source_path."""
    return SimpleNamespace(
        agents={
            n: SimpleNamespace(source_path=path, activates=[SimpleNamespace(name=a) for a in acts])
            for n, (path, acts) in agents.items()
        },
        workflows={n: SimpleNamespace(source_path=path) for n, path in workflows.items()},
    )


@pytest.fixture
def stub_workflow_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.workflows.workflow_agent_names", lambda wf: ("triage",))


def _side() -> SimpleNamespace:
    return _manifest(
        {
            "triage": ("agents/triage.md", ["lookup"]),
            "lookup": ("agents/lookup.md", []),
            "other": ("agents/other.md", []),
        },
        {"support": "workflows/support.yaml", "digest": "workflows/digest.yaml"},
    )


def _uses(paths: set[str], *, benchmarks: set[str] | None = None, baseline=None) -> bool:
    bench = Benchmark(name="support", workflow="support")
    return changed.uses_changed_files(bench, _side(), baseline or _side(), paths, benchmarks or set())


@pytest.mark.usefixtures("stub_workflow_nodes")
class TestUsesChangedFiles:
    def test_nothing_changed(self) -> None:
        assert not _uses(set())

    def test_an_agent_outside_the_workflow_is_unrelated(self) -> None:
        assert not _uses({"agents/other.md"})

    def test_another_workflow_is_unrelated(self) -> None:
        assert not _uses({"workflows/digest.yaml"})

    def test_a_node_and_the_agents_it_activates_count(self) -> None:
        assert _uses({"agents/triage.md"})
        assert _uses({"agents/lookup.md"})  # reached through `activates`, not named in the workflow

    def test_the_workflow_file_counts(self) -> None:
        assert _uses({"workflows/support.yaml"})

    @pytest.mark.parametrize(
        "path", ["tools/refund.py", "skills/x/SKILL.md", "abt.yaml", "uv.lock", "prompts/p.md", "agents/unknown.md"]
    )
    def test_a_file_no_agent_or_workflow_owns_counts(self, path: str) -> None:
        assert _uses({path})  # tools, skills, config and packages feed agents in ways the manifest doesn't map

    def test_the_benchmark_file_counts(self) -> None:
        assert _uses(set(), benchmarks={"support"})
        assert not _uses(set(), benchmarks={"digest"})

    def test_one_relevant_file_among_unrelated_ones_counts(self) -> None:
        assert _uses({"agents/other.md", "agents/lookup.md"})

    def test_a_file_the_baseline_ties_to_the_workflow_counts(self) -> None:
        # `renamed.md` was the baseline's `lookup` agent; your side no longer has it, so only the baseline knows.
        mine = _manifest({"triage": ("agents/triage.md", [])}, {"support": "workflows/support.yaml"})
        base = _manifest(
            {"triage": ("agents/triage.md", ["lookup"]), "lookup": ("agents/renamed.md", [])},
            {"support": "workflows/support.yaml"},
        )
        bench = Benchmark(name="support", workflow="support")
        assert changed.uses_changed_files(bench, mine, base, {"agents/renamed.md"}, set())

    def test_a_file_unrelated_on_both_sides_that_know_it_is_skipped(self) -> None:
        mine = _manifest({"triage": ("agents/triage.md", []), "x": ("agents/x.md", [])}, {"support": "w.yaml"})
        base = _manifest({"triage": ("agents/triage.md", [])}, {"support": "w.yaml"})  # x is new on your side
        bench = Benchmark(name="support", workflow="support")
        assert not changed.uses_changed_files(bench, mine, base, {"agents/x.md"}, set())


@pytest.mark.usefixtures("stub_workflow_nodes")
class TestFilesDefiningSeveralEntities:
    """A Python module can define several agents; one file shared with an unrelated agent is still the workflow's."""

    def test_a_module_shared_with_a_workflow_agent_counts(self) -> None:
        side = _manifest(
            {"triage": ("agents/team.py", []), "other": ("agents/team.py", [])}, {"support": "workflows/support.yaml"}
        )
        bench = Benchmark(name="support", workflow="support")
        assert changed.uses_changed_files(bench, side, side, {"agents/team.py"}, set())

    def test_the_order_agents_are_declared_in_does_not_matter(self) -> None:
        side = _manifest(
            {"other": ("agents/team.py", []), "triage": ("agents/team.py", [])}, {"support": "workflows/support.yaml"}
        )
        bench = Benchmark(name="support", workflow="support")
        assert changed.uses_changed_files(bench, side, side, {"agents/team.py"}, set())

    def test_a_workflow_file_shared_with_this_workflow_counts(self) -> None:
        side = _manifest(
            {"triage": ("agents/triage.md", [])}, {"support": "workflows/all.yaml", "digest": "workflows/all.yaml"}
        )
        bench = Benchmark(name="support", workflow="support")
        assert changed.uses_changed_files(bench, side, side, {"workflows/all.yaml"}, set())

    def test_a_module_whose_agents_are_all_outside_is_unrelated(self) -> None:
        side = _manifest(
            {"triage": ("agents/triage.md", []), "a": ("agents/team.py", []), "b": ("agents/team.py", [])},
            {"support": "workflows/support.yaml"},
        )
        bench = Benchmark(name="support", workflow="support")
        assert not changed.uses_changed_files(bench, side, side, {"agents/team.py"}, set())


def _project(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def test_changed_paths_reports_edited_added_and_removed_files(tmp_path: Path) -> None:
    mine = _project(tmp_path / "mine", {"agents/a.md": "new", "agents/b.md": "same", "agents/added.md": "x"})
    base = _project(tmp_path / "base", {"agents/a.md": "old", "agents/b.md": "same", "agents/gone.md": "x"})
    assert changed.changed_paths(mine, base) == {"agents/a.md", "agents/added.md", "agents/gone.md"}


def test_changed_paths_ignores_bytecode_and_benchmark_files(tmp_path: Path) -> None:
    # The baseline checkout has no benchmarks/ and has never run Python, so both would always look new.
    mine = _project(
        tmp_path / "mine",
        {"agents/a.md": "x", "tools/__pycache__/t.cpython-312.pyc": "b", "benchmarks/b.yaml": "w: 1"},
    )
    base = _project(tmp_path / "base", {"agents/a.md": "x"})
    assert changed.changed_paths(mine, base) == set()


def test_changed_paths_is_stable_when_the_checkout_sits_under_a_symlink(tmp_path: Path) -> None:
    real = _project(tmp_path / "real", {"agents/a.md": "x"})
    link = tmp_path / "link"
    link.symlink_to(real)
    # Hashes resolve each file; keys must stay relative to the project, not "../real/agents/a.md".
    assert changed.changed_paths(link, real) == set()


def test_changed_only_cannot_combine_with_no_baseline() -> None:
    from click.testing import CliRunner

    from abt.cli.bench import _bench_cmd

    result = CliRunner().invoke(_bench_cmd, ["--no-baseline", "--changed-only"])
    assert result.exit_code != 0 and "--changed-only needs a baseline" in str(result.exception or result.output)


def _plan() -> list[tuple[Benchmark, list]]:
    sides = [SimpleNamespace(manifest="base"), SimpleNamespace(manifest="mine")]
    return [(Benchmark(name=n, workflow="w"), sides) for n in ("touched", "untouched")]


def test_drop_unchanged_keeps_only_benchmarks_that_use_changed_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from abt.bench import run as bench_run

    monkeypatch.setattr(bench_run, "changed_paths", lambda *_, **__: {"agents/a.md"})
    monkeypatch.setattr(bench_run, "changed_benchmark_names", lambda *_: set())
    monkeypatch.setattr(bench_run, "uses_changed_files", lambda bench, *_: bench.name == "touched")
    md = tmp_path / "out.md"
    opts = bench_run.BenchOptions(project_root=tmp_path, changed_only=True, output_md=str(md))
    kept = bench_run._drop_unchanged(
        _plan(),
        opts,
        root=tmp_path,
        base_root=tmp_path,
        state=SimpleNamespace(project_rel=Path("proj")),  # type: ignore[arg-type]
        baseline=object(),  # type: ignore[arg-type]
    )
    assert [b.name for b, _ in kept] == ["touched"]
    assert "untouched: skipped (nothing it uses changed)" in capsys.readouterr().err
    assert "untouched: skipped" in md.read_text()  # the PR comment says why a benchmark has no report


def test_drop_unchanged_runs_everything_without_a_baseline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from abt.bench import run as bench_run

    opts = bench_run.BenchOptions(project_root=tmp_path, changed_only=True)
    plan = _plan()
    kept = bench_run._drop_unchanged(plan, opts, root=tmp_path, base_root=None, state=None, baseline=None)
    assert kept == plan
    assert "nothing to compare with" in capsys.readouterr().err


def test_changed_benchmark_names_sees_edited_and_new_files(tmp_path: Path) -> None:
    import subprocess

    from abt.bench.baseline import Baseline, changed_benchmark_names, git_state

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-q")
    _project(tmp_path, {"proj/benchmarks/edited.yaml": "a", "proj/benchmarks/same.yaml": "a"})
    git("add", ".")
    git("commit", "-q", "-m", "base")
    sha = git("rev-parse", "HEAD")
    (tmp_path / "proj/benchmarks/edited.yaml").write_text("b")
    (tmp_path / "proj/benchmarks/new.yaml").write_text("a")  # untracked
    state = git_state(tmp_path / "proj")
    assert state is not None
    assert changed_benchmark_names(state, Baseline(ref=sha, sha=sha, how="ref")) == {"edited", "new"}


def test_changed_paths_sees_lockfile_edits(tmp_path: Path) -> None:
    mine = _project(tmp_path / "mine", {"agents/a.md": "x", "uv.lock": "v2", "abt_packages.lock.yml": "p1"})
    base = _project(tmp_path / "base", {"agents/a.md": "x", "uv.lock": "v1", "abt_packages.lock.yml": "p1"})
    assert changed.changed_paths(mine, base) == {"uv.lock"}


def test_changed_paths_sees_a_lockfile_above_the_project(tmp_path: Path) -> None:
    # A project in a subfolder of the repository keeps uv.lock at the repository root.
    mine = _project(tmp_path / "mine", {"uv.lock": "v2", "proj/agents/a.md": "x"}) / "proj"
    base = _project(tmp_path / "base", {"uv.lock": "v1", "proj/agents/a.md": "x"}) / "proj"
    assert changed.changed_paths(mine, base) == set()  # not looked for unless told how far up the root is
    assert changed.changed_paths(mine, base, repo_levels=1) == {"../uv.lock"}
