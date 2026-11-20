"""Staging: a plan is compiled in a copy, and the real project changes only through an approved, unchanged apply."""

import os
from pathlib import Path

import pytest

from abt.commands.scaffold.stage import (
    PlannedChange,
    StageError,
    apply_changes,
    preserved_environ,
    restore_originals,
    revert_staged,
    stage_changes,
    staging_copy,
)


def test_staging_copy_skips_local_state_and_is_removed_afterwards(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "greeter.md").write_text("hello\n")
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "cache.bin").write_text("cache")
    (tmp_path / ".git").mkdir()

    with staging_copy(tmp_path) as stage:
        assert (stage / "agents" / "greeter.md").read_text() == "hello\n"
        assert not (stage / "target").exists()
        assert not (stage / ".git").exists()
        staged_root = stage

    assert not staged_root.exists()


def test_apply_writes_new_and_existing_files(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    existing = tmp_path / "agents" / "greeter.md"
    existing.write_text("old\n")
    created = tmp_path / "workflows" / "daily.yaml"

    apply_changes(
        [
            PlannedChange(target=existing, original=b"old\n", new="new\n"),
            PlannedChange(target=created, original=None, new="edges: []\n"),
        ]
    )

    assert existing.read_text() == "new\n"
    assert created.read_text() == "edges: []\n"
    assert not list(tmp_path.rglob("*.abt-tmp"))


def test_apply_refuses_when_a_file_changed_since_planning_and_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    first = tmp_path / "agents" / "a.md"
    second = tmp_path / "agents" / "b.md"
    first.write_text("a planned\n")
    second.write_text("b edited meanwhile\n")

    with pytest.raises(StageError, match="changed while the plan was under review"):
        apply_changes(
            [
                PlannedChange(target=first, original=b"a planned\n", new="a new\n"),
                PlannedChange(target=second, original=b"b planned\n", new="b new\n"),
            ]
        )

    assert first.read_text() == "a planned\n"
    assert second.read_text() == "b edited meanwhile\n"


def test_restore_originals_undoes_an_apply(tmp_path: Path) -> None:
    existing = tmp_path / "a.md"
    existing.write_text("old\n")
    created = tmp_path / "b.md"
    changes = [
        PlannedChange(target=existing, original=b"old\n", new="new\n"),
        PlannedChange(target=created, original=None, new="new file\n"),
    ]
    apply_changes(changes)

    restore_originals(changes)

    assert existing.read_text() == "old\n"
    assert not created.exists()


def test_stage_changes_writes_into_the_copy_and_revert_staged_undoes_it(tmp_path: Path) -> None:
    root = tmp_path / "project"
    stage = tmp_path / "stage"
    (root / "agents").mkdir(parents=True)
    (stage / "agents").mkdir(parents=True)
    existing = root / "agents" / "a.md"
    existing.write_text("old\n")
    (stage / "agents" / "a.md").write_text("old\n")
    created = root / "triggers" / "b.yaml"
    changes = [
        PlannedChange(target=existing.resolve(), original=b"old\n", new="new\n"),
        PlannedChange(target=created.resolve(), original=None, new="name: b\n"),
    ]

    backup = stage_changes(root, stage, changes)

    assert (stage / "agents" / "a.md").read_text() == "new\n"
    assert (stage / "triggers" / "b.yaml").read_text() == "name: b\n"
    revert_staged(stage, backup)
    assert (stage / "agents" / "a.md").read_text() == "old\n"
    assert not (stage / "triggers").exists()
    assert existing.read_text() == "old\n", "the real project is never written"


def test_stage_changes_reverts_the_files_it_already_wrote_when_one_write_fails(tmp_path: Path) -> None:
    root = tmp_path / "project"
    stage = tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    (stage / "blocked").write_text("a file, so nothing can be created under it")
    changes = [
        PlannedChange(target=(root / "first.md").resolve(), original=None, new="one"),
        PlannedChange(target=(root / "blocked" / "second.md").resolve(), original=None, new="two"),
    ]

    with pytest.raises(StageError, match="Failed to write generated files"):
        stage_changes(root, stage, changes)

    assert not (stage / "first.md").exists()


def test_preserved_environ_puts_back_what_a_compile_published() -> None:
    before = dict(os.environ)
    with preserved_environ():
        os.environ["ABT_PROJECT_ROOT"] = "/somewhere/else"
    assert os.environ.get("ABT_PROJECT_ROOT") == before.get("ABT_PROJECT_ROOT")


def test_apply_keeps_the_original_files_permissions(tmp_path: Path) -> None:
    target = tmp_path / "agents" / "a.md"
    target.parent.mkdir()
    target.write_text("old\n")
    target.chmod(0o600)

    apply_changes([PlannedChange(target=target, original=b"old\n", new="new\n")])

    assert target.read_text() == "new\n"
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("failure", "raised"), [(OSError("disk full"), StageError), (KeyboardInterrupt(), KeyboardInterrupt)]
)
def test_apply_rolls_back_files_and_new_folders_when_a_write_fails_midway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException, raised: type[BaseException]
) -> None:
    existing = tmp_path / "a.md"
    existing.write_text("old\n")
    created = tmp_path / "triggers" / "b.yaml"
    real_replace = os.replace
    calls: list[int] = []

    def flaky_replace(src, dst):
        calls.append(1)
        if len(calls) == 2:
            raise failure
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)

    with pytest.raises(raised):
        apply_changes(
            [
                PlannedChange(target=existing, original=b"old\n", new="new\n"),
                PlannedChange(target=created, original=None, new="name: b\n"),
            ]
        )

    assert existing.read_text() == "old\n"
    assert not (tmp_path / "triggers").exists()
    assert not list(tmp_path.rglob("*.abt-tmp"))


def test_staging_copy_reports_a_copy_failure_as_a_stage_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    def no_space(*_args, **_kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(shutil, "copytree", no_space)

    with pytest.raises(StageError, match="could not copy the project"):
        with staging_copy(tmp_path):
            pass


def test_staging_copy_sits_next_to_the_project_so_relative_references_resolve(tmp_path: Path) -> None:
    """A path like ``../shared_handlers`` in abt.yaml must mean the same thing for the copy as for the project."""
    project = tmp_path / "proj"
    (project / "agents").mkdir(parents=True)
    (project / "agents" / "a.md").write_text("hello\n")
    (tmp_path / "shared").mkdir()

    with staging_copy(project) as stage:
        assert stage.parent == project.parent
        assert stage.name.startswith(".proj-abt-scaffold-")
        assert (stage / "agents" / "a.md").read_text() == "hello\n"
        assert (stage / ".." / "shared").is_dir()
        staged = stage

    assert not staged.exists()


def test_staging_copy_falls_back_to_the_system_temp_dir_when_the_parent_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    project = tmp_path / "proj"
    project.mkdir()
    (project / "a.md").write_text("hello\n")
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        if kwargs.get("dir") is not None:
            raise PermissionError("read-only parent")
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)

    with staging_copy(project) as stage:
        assert stage.parent != project.parent
        assert (stage / "a.md").read_text() == "hello\n"


def test_staging_copy_hides_itself_from_git_and_keeps_the_projects_gitignore_out(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".gitignore").write_text("secrets.yaml\n")
    (project / "a.md").write_text("hello\n")

    with staging_copy(project) as stage:
        assert (stage / ".gitignore").read_text() == "*\n"
        assert (stage / "a.md").read_text() == "hello\n"
        assert (stage / ".abt-scaffold-run").read_text() == str(os.getpid())

    assert (project / ".gitignore").read_text() == "secrets.yaml\n"


def _stale_copy(parent: Path, name: str, *, pid: int, age_seconds: float, marker: bool = True) -> Path:
    import time

    copy = parent / f".proj-abt-scaffold-{name}"
    copy.mkdir()
    (copy / "a.md").write_text("left behind\n")
    if marker:
        (copy / ".abt-scaffold-run").write_text(str(pid))
        old = time.time() - age_seconds
        os.utime(copy / ".abt-scaffold-run", (old, old))
    return copy


def _dead_pid() -> int:
    import subprocess
    import sys

    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_a_run_removes_only_dead_old_copies_left_by_a_killed_run(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    dead_and_old = _stale_copy(tmp_path, "dead", pid=_dead_pid(), age_seconds=3600)
    alive = _stale_copy(tmp_path, "alive", pid=os.getpid(), age_seconds=3600)
    fresh = _stale_copy(tmp_path, "fresh", pid=_dead_pid(), age_seconds=5)
    not_ours = _stale_copy(tmp_path, "notours", pid=0, age_seconds=3600, marker=False)

    with staging_copy(project):
        pass

    assert not dead_and_old.exists()
    assert alive.exists()  # its process is still running
    assert fresh.exists()  # too new to rule out a run on another machine
    assert not_ours.exists()  # no marker, so it is not ours to delete


def _read_only_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make creating a folder next to the project fail, as it does when the parent isn't writable."""
    import tempfile

    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        if kwargs.get("dir") is not None:
            raise PermissionError("read-only parent")
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)


def test_a_read_only_parent_still_resolves_a_path_that_climbs_one_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "abt.yaml").write_text("paths:\n  handlers: ../shared_handlers\n")
    (tmp_path / "shared_handlers").mkdir()
    (tmp_path / "shared_handlers" / "audit.py").write_text("X = 1\n")
    _read_only_parent(monkeypatch)

    with staging_copy(project) as stage:
        assert stage.parent != project.parent
        assert stage.name == "proj"
        assert (stage / ".." / "shared_handlers" / "audit.py").read_text() == "X = 1\n"
        assert (stage / "abt.yaml").is_file()
        assert not (stage.parent / "proj").is_symlink()  # the project itself is the copy, not a link to the real one


def test_a_read_only_parent_still_resolves_a_path_that_climbs_two_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "outer" / "proj"
    project.mkdir(parents=True)
    (project / "abt.yaml").write_text("paths:\n  skills: [../../packages]\n")
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages" / "tool.md").write_text("shared\n")
    (tmp_path / "outer" / "sibling.md").write_text("beside the project\n")
    _read_only_parent(monkeypatch)

    with staging_copy(project) as stage:
        assert (stage / ".." / ".." / "packages" / "tool.md").read_text() == "shared\n"
        assert (stage / ".." / "sibling.md").read_text() == "beside the project\n"


def test_a_read_only_parent_uses_a_plain_temp_copy_when_nothing_climbs_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "abt.yaml").write_text("paths:\n  skills: [.abt/skills]\n")
    (tmp_path / "unrelated").mkdir()
    _read_only_parent(monkeypatch)

    with staging_copy(project) as stage:
        assert stage.name == "project"
        assert list(stage.parent.iterdir()) == [stage]  # no links to anything outside the project


def test_staging_cleanup_finds_leftovers_of_a_project_whose_name_has_glob_characters(tmp_path: Path) -> None:
    import time

    project = tmp_path / "app[1]"
    project.mkdir()
    leftover = tmp_path / ".app[1]-abt-scaffold-dead"
    leftover.mkdir()
    (leftover / ".abt-scaffold-run").write_text(str(_dead_pid()))
    old = time.time() - 3600
    os.utime(leftover / ".abt-scaffold-run", (old, old))

    with staging_copy(project):
        pass

    assert not leftover.exists()


def test_apply_removes_only_stale_temp_files_a_killed_apply_left_beside_the_target(tmp_path: Path) -> None:
    import time

    agents = tmp_path / "agents"
    agents.mkdir()
    target = agents / "a.md"
    target.write_text("old\n")
    stale = agents / ".a.md.deadbeef.abt-tmp"
    fresh = agents / ".a.md.cafef00d.abt-tmp"
    unrelated = agents / ".notes.txt"
    for leftover in (stale, fresh, unrelated):
        leftover.write_text("x")
    old = time.time() - 3600
    os.utime(stale, (old, old))

    apply_changes([PlannedChange(target=target, original=b"old\n", new="new\n")])

    assert not stale.exists()
    assert fresh.exists()  # could belong to an apply that is running right now
    assert unrelated.exists()
