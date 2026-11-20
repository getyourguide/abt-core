"""Tests for run_results retention: the in-flight registry and the pure pruner."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from abt.commands.clean import _SIZE_CACHE_MIN_QUIESCENT_SECONDS, RunPruneStats, prune_run_results
from abt.infra.io.workspace import (
    active_run_dirs,
    create_run_dir,
    inflight_run_names,
    register_active_run_dir,
    target_lock,
    unregister_active_run_dir,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


class TestActiveRunDirRegistry:
    def test_register_then_unregister_round_trips(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "run_a"
        run_dir.mkdir()

        assert run_dir.resolve() not in active_run_dirs()
        register_active_run_dir(run_dir)
        assert run_dir.resolve() in active_run_dirs()
        unregister_active_run_dir(run_dir)
        assert run_dir.resolve() not in active_run_dirs()

    def test_double_register_needs_two_unregisters(self, tmp_path: Path) -> None:
        """Refcounted, not a plain set: two concurrent runs sharing a dir (a
        workflow run dir re-entered by a retry) must not be freed by the first
        unregister while the second is still live."""
        run_dir = tmp_path / "run_b"
        run_dir.mkdir()

        register_active_run_dir(run_dir)
        register_active_run_dir(run_dir)
        unregister_active_run_dir(run_dir)
        assert run_dir.resolve() in active_run_dirs()

        unregister_active_run_dir(run_dir)
        assert run_dir.resolve() not in active_run_dirs()

    def test_unregister_unknown_dir_is_a_noop(self, tmp_path: Path) -> None:
        """Never raise on an unbalanced reset — a crashed run must not be able to
        take down the finalizer that is trying to clean up after it."""
        unregister_active_run_dir(tmp_path / "never_registered")
        assert (tmp_path / "never_registered").resolve() not in active_run_dirs()

    def test_registry_returns_resolved_paths(self, tmp_path: Path) -> None:
        """The pruner compares against paths it resolved itself, so the registry
        must store resolved paths too — a relative or symlinked registration that
        stored the raw path would never match and would be silently prunable."""
        run_dir = tmp_path / "run_c"
        run_dir.mkdir()
        resolved = register_active_run_dir(Path(run_dir))
        try:
            assert resolved == run_dir.resolve()
            assert resolved.is_absolute()
        finally:
            unregister_active_run_dir(run_dir)

    def test_stale_registrations_age_out(self, tmp_path: Path) -> None:
        """A missed unregister (an early return added between register and
        finalize) must not make a directory unprunable forever. Same principle as
        the Redis PEL's --reclaim-idle-seconds and a k8s Lease's renewTime: the
        holder is presumed dead once its claim goes stale, rather than trusted to
        release it."""
        run_dir = tmp_path / "leaked"
        run_dir.mkdir()

        register_active_run_dir(run_dir)
        try:
            assert run_dir.resolve() in active_run_dirs()
            # The raw view (bound disabled) still sees it, and leaves it alone.
            assert run_dir.resolve() in active_run_dirs(max_age_seconds=None)
            # A registration older than the age bound is ignored...
            assert run_dir.resolve() not in active_run_dirs(max_age_seconds=-1.0)
            # ...and evicted, so the warning fires once rather than on every sweep.
            assert active_run_dirs(max_age_seconds=None) == frozenset()
        finally:
            unregister_active_run_dir(run_dir)

    def test_reregistering_refreshes_the_age(self, tmp_path: Path) -> None:
        """A long workflow that re-enters its own run dir must not age itself out
        mid-run — each registration refreshes the claim, like a lease renewal."""
        run_dir = tmp_path / "renewed"
        run_dir.mkdir()

        register_active_run_dir(run_dir)
        time.sleep(0.02)
        register_active_run_dir(run_dir)
        try:
            assert run_dir.resolve() in active_run_dirs(max_age_seconds=0.01)
        finally:
            unregister_active_run_dir(run_dir)
            unregister_active_run_dir(run_dir)


class TestInflightMarkers:
    """The registry is per-process; the marker under ``target/.inflight`` is what other ``abt`` processes see."""

    @staticmethod
    def _run(tmp_path: Path, name: str = "live_i1") -> Path:
        return tmp_path / "target" / "run_results" / name

    def test_marker_lives_until_the_last_unregister(self, tmp_path: Path) -> None:
        run_dir = self._run(tmp_path)
        marker = tmp_path / "target" / ".inflight" / run_dir.name
        register_active_run_dir(run_dir)
        register_active_run_dir(run_dir)
        assert inflight_run_names(tmp_path / "target") == {run_dir.name}
        unregister_active_run_dir(run_dir)
        assert marker.exists()
        unregister_active_run_dir(run_dir)
        assert not marker.exists()
        assert inflight_run_names(tmp_path / "target") == frozenset()

    def test_other_layouts_get_no_marker(self, tmp_path: Path) -> None:
        """Only ``target/run_results/<name>`` is ever wiped by a reset, so a custom run-results path needs no marker."""
        run_dir = tmp_path / "run_results" / "a"
        run_dir.mkdir(parents=True)
        register_active_run_dir(run_dir)
        create_run_dir(tmp_path / "elsewhere" / "b")
        try:
            assert not (tmp_path / ".inflight").exists()
            assert (tmp_path / "elsewhere" / "b").is_dir()
        finally:
            unregister_active_run_dir(run_dir)

    def test_unregister_does_not_delete_a_marker_a_concurrent_register_just_refreshed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run_dir = self._run(tmp_path)
        marker = tmp_path / "target" / ".inflight" / run_dir.name
        register_active_run_dir(run_dir)
        racer = threading.Thread(target=register_active_run_dir, args=(run_dir,))
        real_unlink = Path.unlink

        def unlink_while_a_run_registers(path: Path, *args: Any, **kwargs: Any) -> None:
            if path.parent.name == ".inflight" and not racer.is_alive() and racer.ident is None:
                racer.start()
                racer.join(0.3)  # with the fix the racer is still blocked on the registry lock here
            real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink_while_a_run_registers)
        unregister_active_run_dir(run_dir)
        racer.join(5)
        monkeypatch.undo()
        try:
            assert marker.exists()
            assert run_dir.resolve() in active_run_dirs()
        finally:
            unregister_active_run_dir(run_dir)

    def test_an_unwritable_marker_never_fails_the_run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def deny(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("read-only")

        monkeypatch.setattr(Path, "touch", deny)
        run_dir = self._run(tmp_path)
        try:
            assert register_active_run_dir(run_dir) == run_dir.resolve()
            create_run_dir(run_dir)
            assert run_dir.is_dir()
        finally:
            unregister_active_run_dir(run_dir)

    def test_create_run_dir_marks_the_directory(self, tmp_path: Path) -> None:
        run_dir = self._run(tmp_path)
        create_run_dir(run_dir)
        assert run_dir.is_dir()
        assert inflight_run_names(tmp_path / "target") == {run_dir.name}
        unregister_active_run_dir(run_dir)  # a run that never registered still clears it when it finishes
        assert inflight_run_names(tmp_path / "target") == frozenset()

    def test_markers_behind_a_symlink_are_not_trusted(self, tmp_path: Path) -> None:
        external = tmp_path / "external"
        external.mkdir()
        (external / "live_i1").touch()
        (tmp_path / "target").mkdir()
        (tmp_path / "target" / ".inflight").symlink_to(external, target_is_directory=True)
        assert inflight_run_names(tmp_path / "target") == frozenset()

    def test_target_lock_proceeds_unlocked_when_the_workspace_cannot_be_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def deny(*_args: object, **_kwargs: object) -> int:
            raise PermissionError("workspace not readable")

        monkeypatch.setattr(os, "open", deny)
        with target_lock(tmp_path / "target"):
            pass

    def test_target_lock_excludes_a_second_holder(self, tmp_path: Path) -> None:
        entered = threading.Event()

        def second_holder() -> None:
            with target_lock(tmp_path / "target"):
                entered.set()

        other = threading.Thread(target=second_holder)
        with target_lock(tmp_path / "target"):
            other.start()
            assert not entered.wait(0.3)
        assert entered.wait(5)
        other.join(5)


def _make_run(root: Path, name: str, *, size: int = 1024, age_days: float = 0.0, ok: bool = True) -> Path:
    """Create ``root/name`` with a repos/ payload of *size* bytes and a run_results.json."""
    run_dir = root / name
    (run_dir / "repos").mkdir(parents=True)
    (run_dir / "repos" / "blob.bin").write_bytes(b"x" * size)
    (run_dir / "run_results.json").write_text(json.dumps({"result": {"ok": ok}}), encoding="utf-8")
    stamp = time.time() - (age_days * 86400)
    os.utime(run_dir, (stamp, stamp))
    return run_dir


class TestPruneRunResults:
    def test_missing_directory_is_a_noop(self, tmp_path: Path) -> None:
        stats = prune_run_results(tmp_path / "nope", keep=1)
        assert stats == RunPruneStats(removed=0, kept=0, freed_bytes=0, skipped_active=0)

    def test_keep_retains_the_n_newest(self, tmp_path: Path) -> None:
        for i in range(5):
            _make_run(tmp_path, f"run_{i}", age_days=float(i))

        stats = prune_run_results(tmp_path, keep=2)

        assert stats.removed == 3
        assert stats.kept == 2
        assert {p.name for p in tmp_path.iterdir()} == {"run_0", "run_1"}

    def test_older_than_days_retains_recent_runs(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "fresh", age_days=0.0)
        _make_run(tmp_path, "stale", age_days=10.0)

        stats = prune_run_results(tmp_path, older_than_days=5.0)

        assert stats.removed == 1
        assert {p.name for p in tmp_path.iterdir()} == {"fresh"}

    def test_keep_and_age_are_an_or_not_an_and(self, tmp_path: Path) -> None:
        """Existing ``abt clean --runs`` contract: satisfying EITHER condition keeps
        the run. ``old_but_newest`` fails the age test but wins on count."""
        _make_run(tmp_path, "old_but_newest", age_days=10.0)
        _make_run(tmp_path, "older", age_days=20.0)

        stats = prune_run_results(tmp_path, keep=1, older_than_days=5.0)

        assert stats.removed == 1
        assert {p.name for p in tmp_path.iterdir()} == {"old_but_newest"}

    def test_excluded_dirs_are_never_removed(self, tmp_path: Path) -> None:
        """An in-flight run is untouchable even when it is the oldest and every
        retention rule says to drop it."""
        live = _make_run(tmp_path, "live", age_days=99.0)
        _make_run(tmp_path, "dead", age_days=99.0)

        stats = prune_run_results(tmp_path, keep=0, older_than_days=1.0, exclude=frozenset({live.resolve()}))

        assert stats.skipped_active == 1
        assert stats.removed == 1
        assert {p.name for p in tmp_path.iterdir()} == {"live"}

    def test_byte_budget_evicts_oldest_beyond_the_ceiling(self, tmp_path: Path) -> None:
        """``keep`` says hold all three; the budget only fits two, so the oldest goes."""
        for i in range(3):
            _make_run(tmp_path, f"run_{i}", size=1000, age_days=float(i))

        stats = prune_run_results(tmp_path, keep=10, max_total_bytes=2500)

        assert stats.removed == 1
        assert {p.name for p in tmp_path.iterdir()} == {"run_0", "run_1"}
        assert stats.freed_bytes >= 1000

    def test_byte_budget_never_evicts_an_active_dir(self, tmp_path: Path) -> None:
        """Even a budget blown wide open by one huge in-flight run must not delete
        it — the sweep gives up on the ceiling rather than corrupt a live run."""
        live = _make_run(tmp_path, "live", size=100_000, age_days=99.0)

        stats = prune_run_results(tmp_path, keep=10, max_total_bytes=1000, exclude=frozenset({live.resolve()}))

        assert stats.removed == 0
        assert stats.skipped_active == 1
        assert live.exists()

    def test_dry_run_reports_without_deleting(self, tmp_path: Path) -> None:
        for i in range(3):
            _make_run(tmp_path, f"run_{i}", age_days=float(i))

        stats = prune_run_results(tmp_path, keep=1, dry_run=True)

        assert stats.removed == 2
        assert len(list(tmp_path.iterdir())) == 3

    def test_no_policy_removes_nothing(self, tmp_path: Path) -> None:
        """All limits None = retention disabled. Must not be read as 'keep zero'."""
        for i in range(3):
            _make_run(tmp_path, f"run_{i}", age_days=float(i))

        stats = prune_run_results(tmp_path)

        assert stats.removed == 0
        assert stats.kept == 3
        assert len(list(tmp_path.iterdir())) == 3

    def test_hidden_entries_and_files_are_ignored(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "run_0", age_days=99.0)
        (tmp_path / ".hidden_dir").mkdir()
        (tmp_path / "loose_file.json").write_text("{}", encoding="utf-8")

        stats = prune_run_results(tmp_path, keep=0)

        assert stats.removed == 1
        assert (tmp_path / ".hidden_dir").exists()
        assert (tmp_path / "loose_file.json").exists()

    def test_reports_total_bytes_of_survivors(self, tmp_path: Path) -> None:
        """The alertable SLI is 'how close to the ceiling are we', not 'what did we
        just delete' — Prometheus exposes tsdb size for exactly this reason."""
        for i in range(3):
            _make_run(tmp_path, f"run_{i}", size=1000, age_days=float(i))

        stats = prune_run_results(tmp_path, keep=2)

        assert stats.removed == 1
        # Two survivors of ~1000 bytes each, plus small directory overhead.
        assert stats.total_bytes >= 2000

    def test_total_bytes_counts_in_flight_runs_on_every_path(self, tmp_path: Path) -> None:
        """An in-flight run occupies the same volume as a survivor. Omitting it makes
        total_bytes under-report exactly when the worker is busiest, which is the one
        moment an operator sizing the volume against it must not be misled.

        Both return paths are checked: the ``no_policy`` early return must include excluded entries in the total.
        """
        live = _make_run(tmp_path, "live", size=4000)
        _make_run(tmp_path, "done", size=1000)
        exclude = frozenset({live.resolve()})

        swept = prune_run_results(tmp_path, keep=10, exclude=exclude)
        untouched = prune_run_results(tmp_path, exclude=exclude)

        assert swept.skipped_active == 1
        assert swept.total_bytes >= 5000
        assert untouched.removed == 0
        assert untouched.total_bytes >= 5000

    def test_total_bytes_does_not_serve_a_stale_size_for_an_in_flight_run(self, tmp_path: Path) -> None:
        """The size cache keys on the directory's own mtime, but a clone growing under
        ``<run>/repos/`` never moves it. So a dispatch running longer than the
        quiescence window reads as finished, gets cached, and then under-reports
        everything it clones for the rest of the TTL — precisely while the volume is
        filling fastest. In-flight directories are therefore measured uncached.
        """
        live = _make_run(tmp_path, "live", size=1000)
        _make_run(tmp_path, "done", size=1000)
        exclude = frozenset({live.resolve()})
        # Long-running dispatch: created a while ago, still cloning.
        aged = time.time() - (_SIZE_CACHE_MIN_QUIESCENT_SECONDS + 60)
        os.utime(live, (aged, aged))

        first = prune_run_results(tmp_path, keep=10, exclude=exclude).total_bytes
        (live / "repos" / "late.bin").write_bytes(b"x" * 500_000)
        os.utime(live, (aged, aged))  # the clone did not touch the run dir's mtime
        second = prune_run_results(tmp_path, keep=10, exclude=exclude).total_bytes

        assert second >= first + 500_000

    def test_older_than_zero_days_does_not_disable_the_count_rule(self, tmp_path: Path) -> None:
        """``--run-results-max-age-hours 0`` (and ``abt clean --runs
        --older-than 0``) means "nothing is too new to delete", so ``keep`` decides.

        The bug it guards: a falsy ``if older_than_days`` guard left cutoff at 0.0
        while ``keep_by_age`` still fired for every directory (all mtimes are >=
        0.0), so an operator asking for "age doesn't matter, use the count limit"
        got everything kept forever and only the byte budget doing any work.
        """
        for i in range(4):
            _make_run(tmp_path, f"run_{i}", age_days=float(i))

        stats = prune_run_results(tmp_path, keep=1, older_than_days=0.0)

        assert stats.removed == 3
        assert {p.name for p in tmp_path.iterdir()} == {"run_0"}

    def test_older_than_zero_days_alone_removes_everything(self, tmp_path: Path) -> None:
        """With no count rule to fall back on, age 0 keeps nothing — the sane
        reading of "nothing is too new to delete"."""
        _make_run(tmp_path, "run_0", age_days=0.0)

        stats = prune_run_results(tmp_path, older_than_days=0.0)

        assert stats.removed == 1
        assert list(tmp_path.iterdir()) == []

    def test_measure_total_bytes_false_skips_the_walk(self, tmp_path: Path) -> None:
        """The job-boundary hook reads only repos_reclaimed/freed_bytes, and the
        total_bytes measurement walks every survivor AND every excluded in-flight
        checkout. Opting out must skip that walk, not merely hide the number."""
        from unittest.mock import patch

        import abt.commands.clean as clean_mod

        run_dir = _make_run(tmp_path, "run_0", size=2048, age_days=0.0)

        with patch.object(clean_mod, "_dir_size_bytes", wraps=clean_mod._dir_size_bytes) as sizer:
            stats = prune_run_results(tmp_path, keep=10, reclaim_repos=True, measure_total_bytes=False)

        assert stats.total_bytes == 0
        assert stats.repos_reclaimed == 1
        # Only reclaim_repos_cache's own pre-delete measurement of repos/, never the
        # run dir itself.
        assert [call.args[0] for call in sizer.call_args_list] == [run_dir / "repos"]

    def test_measure_total_bytes_is_on_by_default(self, tmp_path: Path) -> None:
        """The worker's /health payload and run_results_pruned metric report
        total_bytes for every enabled policy, budget or not."""
        _make_run(tmp_path, "run_0", size=2048, age_days=0.0)

        assert prune_run_results(tmp_path, keep=10).total_bytes >= 2048


class TestDirSizeCache:
    """The size cache is only sound for trees that have stopped changing."""

    def test_a_recently_touched_dir_is_never_cached(self, tmp_path: Path) -> None:
        """A run dir measured while repos/ was still cloning must not have its
        near-zero size remembered. Adding files *beneath* an existing subdirectory
        does not change the top dir's mtime, so an mtime-keyed cache would keep
        returning the stale value even after the clone reached gigabytes — the byte
        budget would then under-count its largest contributor and never evict.
        """
        from abt.commands.clean import _dir_size_bytes

        run_dir = tmp_path / "cloning"
        (run_dir / "repos").mkdir(parents=True)
        (run_dir / "repos" / "part.bin").write_bytes(b"x" * 100)

        first = _dir_size_bytes(run_dir)
        # Grows underneath repos/, leaving run_dir's own mtime untouched.
        mtime_before = run_dir.stat().st_mtime
        (run_dir / "repos" / "rest.bin").write_bytes(b"x" * 10_000)
        assert run_dir.stat().st_mtime == mtime_before

        second = _dir_size_bytes(run_dir)

        assert first >= 100
        assert second >= 10_100

    def test_a_quiescent_dir_is_cached_but_the_entry_expires(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Caching an immutable finished run is the whole point — but the entry
        still has to expire, because a stale top-level mtime cannot prove the tree
        below it stopped growing."""
        import abt.commands.clean as clean_mod

        run_dir = tmp_path / "settled"
        (run_dir / "repos").mkdir(parents=True)
        (run_dir / "repos" / "part.bin").write_bytes(b"x" * 100)
        old = time.time() - 10_000
        os.utime(run_dir, (old, old))

        assert clean_mod._dir_size_bytes(run_dir) >= 100
        (run_dir / "repos" / "rest.bin").write_bytes(b"x" * 10_000)
        os.utime(run_dir, (old, old))
        # Still inside the TTL: the cached value is deliberately reused.
        assert clean_mod._dir_size_bytes(run_dir) < 10_000

        monkeypatch.setattr(clean_mod, "_SIZE_CACHE_TTL_SECONDS", -1.0)

        assert clean_mod._dir_size_bytes(run_dir) >= 10_100

    def test_expired_entries_are_purged_so_the_cache_stays_bounded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same mechanism, second job: without a TTL the cache grew one entry per
        run dir ever seen and never dropped entries for deleted directories."""
        import abt.commands.clean as clean_mod

        old = time.time() - 10_000
        for name in ("gone_a", "gone_b"):
            d = tmp_path / name
            d.mkdir()
            (d / "f.bin").write_bytes(b"x")
            os.utime(d, (old, old))
            clean_mod._dir_size_bytes(d)
            shutil.rmtree(d)

        assert len(clean_mod._dir_size_cache) >= 2

        monkeypatch.setattr(clean_mod, "_SIZE_CACHE_TTL_SECONDS", -1.0)
        survivor = tmp_path / "survivor"
        survivor.mkdir()
        (survivor / "f.bin").write_bytes(b"x")
        os.utime(survivor, (old, old))
        clean_mod._dir_size_bytes(survivor)

        remembered = {path for path, _mtime in clean_mod._dir_size_cache}
        assert str(tmp_path / "gone_a") not in remembered
        assert str(tmp_path / "gone_b") not in remembered


class TestFailureAwareRetention:
    def test_recent_failures_survive_the_count_limit(self, tmp_path: Path) -> None:
        """The crashed run is the one on-call needs. Deleting it while keeping
        successes is exactly backwards."""
        _make_run(tmp_path, "ok_new", age_days=0.0, ok=True)
        _make_run(tmp_path, "ok_mid", age_days=1.0, ok=True)
        _make_run(tmp_path, "boom", age_days=2.0, ok=False)

        stats = prune_run_results(tmp_path, keep=1, keep_failed=1)

        assert {p.name for p in tmp_path.iterdir()} == {"ok_new", "boom"}
        assert stats.removed == 1

    def test_only_the_n_most_recent_failures_survive(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "boom_new", age_days=1.0, ok=False)
        _make_run(tmp_path, "boom_old", age_days=2.0, ok=False)

        prune_run_results(tmp_path, keep=0, keep_failed=1)

        assert {p.name for p in tmp_path.iterdir()} == {"boom_new"}

    def test_unreadable_status_is_treated_as_failed(self, tmp_path: Path) -> None:
        """A run dir with no parseable run_results.json is usually a run that died
        before it could write one — the most interesting case of all. Bias toward
        keeping it rather than silently binning the evidence."""
        run_dir = _make_run(tmp_path, "truncated", age_days=5.0)
        (run_dir / "run_results.json").write_text("{not json", encoding="utf-8")

        prune_run_results(tmp_path, keep=0, keep_failed=1)

        assert run_dir.exists()

    def test_a_workflow_dir_does_not_consume_a_keep_failed_slot(self, tmp_path: Path) -> None:
        """A workflow run dir holds only repos/ — never a run_results.json — so
        the "missing status means failed" bias classifies every one of them as
        failed and lets them occupy keep_failed slots forever, immune to the count
        and age rules. With --no-reclaim-repos-cache that pins gigabyte checkouts.

        Only the real agent run below may claim the single slot; the workflow dir
        must fall through to the ordinary count rule and be deleted.
        """
        workflow_dir = tmp_path / "workflow-run-1"
        (workflow_dir / "repos" / "org___repo").mkdir(parents=True)
        (workflow_dir / "repos" / "org___repo" / "big.bin").write_bytes(b"x" * 4096)
        stamp = time.time() - 86400
        os.utime(workflow_dir, (stamp, stamp))
        agent_boom = _make_run(tmp_path, "agent_boom", age_days=2.0, ok=False)

        prune_run_results(tmp_path, keep=0, keep_failed=1)

        assert not workflow_dir.exists()
        assert agent_boom.exists()

    def test_a_run_log_alone_is_enough_to_claim_a_slot(self, tmp_path: Path) -> None:
        """The bias-toward-evidence behavior stays for directories that really are
        agent runs: a run that died before writing run_results.json still has its
        run.log, and that log is the single most interesting thing on the disk."""
        crashed = tmp_path / "crashed"
        crashed.mkdir()
        (crashed / "run.log").write_text("traceback...", encoding="utf-8")
        stamp = time.time() - (5 * 86400)
        os.utime(crashed, (stamp, stamp))

        prune_run_results(tmp_path, keep=0, keep_failed=1)

        assert crashed.exists()

    def test_keep_failed_none_disables_the_rule(self, tmp_path: Path) -> None:
        _make_run(tmp_path, "boom", age_days=5.0, ok=False)

        prune_run_results(tmp_path, keep=0)

        assert not (tmp_path / "boom").exists()

    def test_byte_budget_can_still_evict_a_kept_failure(self, tmp_path: Path) -> None:
        """A hard ceiling outranks every soft preference except an in-flight run —
        otherwise a run of failures fills the disk and nothing can stop it."""
        _make_run(tmp_path, "boom_new", size=5000, age_days=1.0, ok=False)
        _make_run(tmp_path, "boom_old", size=5000, age_days=2.0, ok=False)

        prune_run_results(tmp_path, keep=0, keep_failed=5, max_total_bytes=6000)

        assert (tmp_path / "boom_new").exists()
        assert not (tmp_path / "boom_old").exists()


class TestReposCacheReclaim:
    def test_reclaim_removes_only_the_repos_subdir(self, tmp_path: Path) -> None:
        from abt.commands.clean import reclaim_repos_cache

        run_dir = _make_run(tmp_path, "run_0", size=4096)
        (run_dir / "run.log").write_text("evidence", encoding="utf-8")

        freed = reclaim_repos_cache(run_dir)

        assert freed >= 4096
        assert not (run_dir / "repos").exists()
        assert (run_dir / "run.log").read_text(encoding="utf-8") == "evidence"
        assert (run_dir / "run_results.json").exists()

    def test_reclaim_is_a_noop_without_a_repos_dir(self, tmp_path: Path) -> None:
        from abt.commands.clean import reclaim_repos_cache

        run_dir = tmp_path / "bare"
        run_dir.mkdir()

        assert reclaim_repos_cache(run_dir) == 0

    def test_sweep_reclaims_repos_from_runs_it_otherwise_keeps(self, tmp_path: Path) -> None:
        """The whole point: a run young enough to keep still surrenders its clone
        cache, because the cache is only useful during the run that made it."""
        run_dir = _make_run(tmp_path, "recent", size=8192, age_days=0.0)

        stats = prune_run_results(tmp_path, keep=10, reclaim_repos=True)

        assert stats.removed == 0
        assert run_dir.exists()
        assert not (run_dir / "repos").exists()
        assert stats.repos_reclaimed == 1

    def test_sweep_never_reclaims_repos_from_an_in_flight_run(self, tmp_path: Path) -> None:
        """Deleting a live run's checkout mid-clone is the worst thing this feature
        could do — worse than the disk filling."""
        live = _make_run(tmp_path, "live", size=8192, age_days=0.0)

        stats = prune_run_results(tmp_path, keep=10, reclaim_repos=True, exclude=frozenset({live.resolve()}))

        assert (live / "repos").exists()
        assert stats.repos_reclaimed == 0

    def test_a_failed_reclaim_is_not_counted_as_reclaimed(self, tmp_path: Path) -> None:
        """``reclaim_repos_cache`` warns and returns 0 when the tree survives its
        ``rmtree`` (ignore_errors hides a permissions problem or a busy mount), but the
        caller counted the attempt regardless — so /health and the metric reported
        caches reclaimed while they were still occupying the volume. Reporting cleanup
        that did not happen is how the job-boundary no-op stayed invisible the first
        time; the counter has to follow the disk, like ``removed`` does.
        """
        from unittest.mock import patch

        run_dir = _make_run(tmp_path, "stubborn", size=8192, age_days=0.0)

        with patch("abt.commands.clean.shutil.rmtree", lambda *a, **k: None):
            stats = prune_run_results(tmp_path, keep=10, reclaim_repos=True)

        assert (run_dir / "repos").is_dir()  # the reclaim genuinely failed
        assert stats.repos_reclaimed == 0
        assert stats.freed_bytes == 0

    def test_reclaim_repos_off_by_default(self, tmp_path: Path) -> None:
        run_dir = _make_run(tmp_path, "recent", size=4096, age_days=0.0)

        prune_run_results(tmp_path, keep=10)

        assert (run_dir / "repos").exists()


class TestRunDirRegistrationSites:
    def test_agent_run_registers_and_finalize_unregisters(self) -> None:
        """agent_run.py must register the dir it sets agent_run_dir_var to, and
        finalize_agent_workspace_run must drop it — an unregistered live run is
        exactly the dir a sweep would delete mid-write."""
        agent_run_src = (_REPO_ROOT / "src/abt/core/orchestrator/agent_run.py").read_text(encoding="utf-8")
        finalize_src = (_REPO_ROOT / "src/abt/core/components/workspace_phase.py").read_text(encoding="utf-8")

        assert "register_active_run_dir(run_dir)" in agent_run_src
        assert "unregister_active_run_dir(" in finalize_src

    def test_workflow_phase_registers_its_own_run_dir(self) -> None:
        """get_repos_root() puts git clones under <run_results>/<workflow_run_id>/repos,
        a directory no per-agent registration covers."""
        workflow_src = (_REPO_ROOT / "src/abt/commands/dispatch_run/workflow_phase.py").read_text(encoding="utf-8")

        assert "register_active_run_dir(" in workflow_src
        assert "unregister_active_run_dir(" in workflow_src

    def test_finalize_agent_workspace_run_unregisters_the_registered_dir(self, tmp_path: Path) -> None:
        """Behavioral pin on the release half: register the dir, run the real
        finalize function against it, and prove the same path drops out of
        active_run_dirs(). A substring grep can't catch a dead branch or a
        release call given the wrong variable — this can."""
        from abt.contracts.types import RunResult
        from abt.core.components.run_logger import RunLogger
        from abt.core.components.workspace_phase import finalize_agent_workspace_run
        from abt.infra.io.workspace import agent_run_dir_var

        run_dir = tmp_path / "run_x"
        run_dir.mkdir()
        workspace_dir = tmp_path / "workspace_x"
        workspace_dir.mkdir()

        register_active_run_dir(run_dir)
        token_run_dir = agent_run_dir_var.set(run_dir)
        try:
            assert run_dir.resolve() in active_run_dirs()

            finalize_agent_workspace_run(
                run_results_dir=run_dir,
                workspace_dir=workspace_dir,
                run_id="run_x",
                agent_name="agent",
                prompt="prompt",
                result=RunResult(ok=True, agent_name="agent"),
                started_at=time.monotonic(),
                model_id=None,
                write_run_result_json=False,
                file_logger=RunLogger(run_dir, enabled=False, cli_log_handler_active=True),
                token_run_dir=token_run_dir,
            )

            assert run_dir.resolve() not in active_run_dirs()
        finally:
            # Balance the process-global registry even if the assertions above
            # failed partway through, so a failure here can't poison later tests.
            if run_dir.resolve() in active_run_dirs():
                unregister_active_run_dir(run_dir)

    def test_workflow_run_dir_matches_get_repos_root_under_a_custom_workspace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: the registered workflow dir must be the parent of
        get_repos_root() even when AGENT_WORKSPACE_DIR points somewhere other than
        the project root.

        Nothing is stubbed here — AGENT_WORKSPACE_DIR is really set, and
        get_repos_root() really resolves through resolve_agent_workspace_dir(). The
        previous version of this test monkeypatched get_run_results_dir() to return
        the project-root-derived base, i.e. it assumed the very equality under test
        and passed against a formula that only holds when the env var is unset.

        The old formula (``run_results_dir_from_workspace(workspace or root) /
        safe_path_segment(run_id)``) is asserted to be *wrong* here on purpose: it
        would register a directory in the project-root tree while the clones landed
        under AGENT_WORKSPACE_DIR, leaving the sweep free to delete a live
        workflow's checkout mid-run.
        """
        import abt.infra.io.workspace as workspace_mod
        from abt.commands.dispatch_run.workflow_phase import workflow_run_dir_for
        from abt.infra.io.workspace import run_results_dir_from_workspace

        project_root = tmp_path / "project"
        workspace = tmp_path / "elsewhere"
        project_root.mkdir()
        workspace.mkdir()
        monkeypatch.setenv("ABT_PROJECT_ROOT", str(project_root))
        monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(workspace))

        run_id = "workflow-run-42"
        token = workspace_mod.workflow_run_id_var.set(run_id)
        try:
            registered = workflow_run_dir_for(run_id)

            assert registered == workspace_mod.get_repos_root().parent
            # And the two derivations really do diverge here, so the assertion
            # above is discriminating rather than vacuously true.
            old_base = run_results_dir_from_workspace(project_root)
            assert old_base is not None
            assert registered != old_base / run_id
            assert workspace in registered.parents
        finally:
            workspace_mod.workflow_run_id_var.reset(token)

    def test_workflow_phase_registers_the_choke_point_derived_dir(self) -> None:
        """The other half: the helper is only useful if the registration
        actually calls it. Guards against the register line drifting back to a
        project-root-derived expression that the behavioral test above cannot see.
        """
        workflow_src = (_REPO_ROOT / "src/abt/commands/dispatch_run/workflow_phase.py").read_text(encoding="utf-8")
        line = next(ln for ln in workflow_src.splitlines() if ln.strip().startswith("workflow_run_dir = "))

        assert line.split("=", 1)[1].strip() == "workflow_run_dir_for(run_id)"
        assert "register_active_run_dir(workflow_run_dir)" in workflow_src
