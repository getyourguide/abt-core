"""Remove workspace artifacts (dbt ``clean``-style)."""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from abt.log import get_logger
from abt.project import ProjectContext, reset_artifacts_dir
from abt.project.artifacts import artifacts_reset_preview
from abt.project_root import require_project_root

logger = get_logger(__name__)


def clean_project(project_root: str | Path, *, workspace: str | Path | None = None) -> Path:
    """Delete ``<workspace>/artifacts`` and recreate an empty ``target/`` directory.

    *workspace* defaults to ``AGENT_WORKSPACE_DIR`` or the project root (same as other commands).
    Returns the path to the ``artifacts`` directory.
    """
    ctx = _artifacts_context(project_root, workspace)
    reset_artifacts_dir(ctx.workspace)
    art = (ctx.workspace / "target").resolve()
    logger.info("Cleaned artifacts under %s", art)
    return art


def preview_clean_project(project_root: str | Path, *, workspace: str | Path | None = None) -> tuple[Path, list[Path]]:
    """What :func:`clean_project` would delete, as ``(target_dir, paths)``. Removes nothing."""
    ctx = _artifacts_context(project_root, workspace)
    return ctx.workspace.resolve() / "target", artifacts_reset_preview(ctx.workspace)


def _artifacts_context(project_root: str | Path, workspace: str | Path | None) -> ProjectContext:
    root = require_project_root(str(project_root))
    os.environ["ABT_PROJECT_ROOT"] = str(root)
    if workspace is not None:
        os.environ["AGENT_WORKSPACE_DIR"] = str(Path(workspace).resolve())
    ctx = ProjectContext.from_root(root)
    ctx.apply_env()
    return ctx


@dataclass(frozen=True, slots=True)
class RunPruneStats:
    """Outcome of one retention sweep over ``target/run_results``."""

    removed: int = 0
    kept: int = 0
    freed_bytes: int = 0
    skipped_active: int = 0
    #: Size of everything still on disk after the sweep. This, not ``freed_bytes``,
    #: is the number to alert on — same reason Prometheus exposes tsdb size next to
    #: its retention settings: you want to know you are approaching the ceiling, not
    #: merely that deletions happened.
    total_bytes: int = 0
    #: Run dirs that kept their artifacts but surrendered their ``repos/`` clone cache.
    repos_reclaimed: int = 0


#: A directory measured while it is still being written must never be remembered as
#: its half-written size. A directory's own mtime does *not* change when content is
#: added beneath an existing subdirectory, so keying on mtime alone is only sound for
#: trees that are already immutable: a run dir measured while ``repos/`` existed but
#: was still cloning would cache a near-zero size and keep returning it after the
#: clone reached gigabytes, and the byte budget would then under-count its single
#: largest contributor and never evict. Two guards, one mechanism:
#:
#: 1. A directory whose mtime is within ``_SIZE_CACHE_MIN_QUIESCENT_SECONDS`` is
#:    measured but not stored — recently touched means possibly still being written.
#: 2. Stored entries expire after ``_SIZE_CACHE_TTL_SECONDS``, which bounds staleness
#:    for the "top-level mtime is old but content underneath is still growing" case
#:    that guard 1 cannot see. Bounds it, not eliminates it — so the one set of
#:    directories known to be in that state, the in-flight runs in ``exclude``, is
#:    measured with ``use_cache=False`` rather than relying on the bound.
#:
#: The TTL also bounds the cache itself: expired entries are purged whenever a new one
#: is written, so a directory that has since been deleted stops being remembered.
_SIZE_CACHE_MIN_QUIESCENT_SECONDS = 120.0
_SIZE_CACHE_TTL_SECONDS = 300.0

#: ``(path, mtime) -> (size, cached_at_monotonic)``. A finished run directory never
#: changes, so re-walking a 100k-file clone on every sweep is pure waste — Prometheus
#: and BuildKit both keep size in block/record metadata rather than re-measuring
#: immutable data.
_dir_size_cache: dict[tuple[str, float], tuple[int, float]] = {}


def _purge_expired_dir_sizes(now: float) -> None:
    """Drop entries past their TTL. Also what keeps ``_dir_size_cache`` bounded."""
    expired = [
        key for key, (_size, cached_at) in _dir_size_cache.items() if (now - cached_at) > _SIZE_CACHE_TTL_SECONDS
    ]
    for key in expired:
        del _dir_size_cache[key]


def _dir_size_bytes(path: Path, *, use_cache: bool = True) -> int:
    """Recursive apparent size of *path*, ignoring anything that races away mid-walk."""
    key: tuple[str, float] | None = None
    mtime: float | None = None
    now = time.monotonic()
    if use_cache:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime is not None:
            key = (str(path), mtime)
            hit = _dir_size_cache.get(key)
            if hit is not None:
                size, cached_at = hit
                if (now - cached_at) <= _SIZE_CACHE_TTL_SECONDS:
                    return size
                del _dir_size_cache[key]
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _exc: None):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    quiescent = mtime is not None and (time.time() - mtime) >= _SIZE_CACHE_MIN_QUIESCENT_SECONDS
    if key is not None and quiescent:
        _purge_expired_dir_sizes(now)
        _dir_size_cache[key] = (total, now)
    return total


def reclaim_repos_cache(run_dir: Path) -> int:
    """Delete *run_dir*'s ``repos/`` clone cache. Returns bytes freed.

    ``repos/`` holds git checkouts that ``get_repos_root()`` keeps only so nodes
    within one workflow run avoid re-cloning what a sibling already fetched. Once
    that run is over the cache is re-creatable dead weight, while the sibling files
    (``run.log``, ``run_results.json``) are small and are the actual evidence — so
    the two get very different lifetimes, the way Jenkins separates build artifacts
    from build metadata.

    Never raises: a failed reclaim is a missed optimization, not an error.
    """
    repos = run_dir / "repos"
    if not repos.is_dir():
        return 0
    freed = _dir_size_bytes(repos, use_cache=False)
    shutil.rmtree(repos, ignore_errors=True)
    if repos.exists():
        logger.warning("Could not fully reclaim repos cache at %s", repos)
        return 0
    return freed


def _is_agent_run_dir(run_dir: Path) -> bool:
    """True if *run_dir* looks like an actual agent run, not just a scratch tree.

    A *workflow* run directory holds only ``repos/`` — the shared clone cache keyed
    on the top-level workflow run_id — and never a ``run.log`` or ``run_results.json``.
    Without this check every such directory reads as "failed" (see :func:`_run_failed`)
    and permanently occupies a ``keep_failed`` slot, immune to the count and age rules;
    with ``--no-reclaim-repos-cache`` that pins whole gigabyte checkouts forever. Only
    directories that carry evidence get to claim an evidence-preservation slot.
    """
    return (run_dir / "run.log").exists() or (run_dir / "run_results.json").exists()


def _run_failed(run_dir: Path) -> bool:
    """True if *run_dir*'s recorded outcome is anything other than a clean success.

    A missing or unparseable ``run_results.json`` counts as failed on purpose: that
    is usually a run that died before it could write one, which is the single most
    interesting thing in the directory. Bias toward keeping the evidence.
    """
    target = run_dir / "run_results.json"
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    result = payload.get("result")
    if not isinstance(result, dict):
        return True
    return not bool(result.get("ok"))


def prune_run_results(
    run_results: Path,
    *,
    keep: int | None = None,
    older_than_days: float | None = None,
    max_total_bytes: int | None = None,
    keep_failed: int | None = None,
    reclaim_repos: bool = False,
    exclude: frozenset[Path] = frozenset(),
    dry_run: bool = False,
    measure_total_bytes: bool = True,
) -> RunPruneStats:
    """Delete old ``run_results/<run_id>/`` directories. Pure: touches no env vars.

    Precedence, highest first:

    1. Anything in *exclude* (an in-flight run) is always kept, never counted
       against *max_total_bytes*, and never stripped of its ``repos/`` cache.
    2. A failed run is kept if it is among the *keep_failed* most recent failures.
    3. Otherwise a run is kept if it satisfies EITHER *keep* (index < keep, newest
       first) OR *older_than_days*. ``abt clean --runs``' long-standing contract.
    4. *max_total_bytes* is a hard ceiling that may evict runs rules 2-3 kept: while
       the surviving non-excluded set exceeds the budget, the oldest survivor goes.

    With every limit ``None`` and *reclaim_repos* false, nothing is touched —
    retention is off, not "keep zero".

    *reclaim_repos* strips the ``repos/`` clone cache from every surviving,
    non-excluded run. Orthogonal to the limits above: a run can keep its artifacts
    and still surrender gigabytes of re-clonable checkout.

    *measure_total_bytes* controls whether ``total_bytes`` is computed. It is an
    explicit parameter rather than an "only when *max_total_bytes* is set" heuristic
    because the worker reports ``total_bytes`` in ``/health`` and in the
    ``run_results_pruned`` metric for *every* enabled policy, budget or not. Pass
    ``False`` from callers that read only ``removed``/``repos_reclaimed``/
    ``freed_bytes`` — the measurement is a full recursive walk of every survivor
    *and* every excluded in-flight checkout, which is the most expensive thing in
    this function.
    """
    if not run_results.is_dir():
        return RunPruneStats()

    entries: list[tuple[Path, float]] = []
    excluded: list[Path] = []
    for p in run_results.iterdir():
        if not p.is_dir() or p.name.startswith("."):
            continue
        if p.resolve() in exclude:
            excluded.append(p)
            continue
        try:
            entries.append((p, p.stat().st_mtime))
        except OSError:
            continue
    entries.sort(key=lambda x: x[1], reverse=True)
    skipped_active = len(excluded)

    # ``total_bytes`` is what the volume actually holds after the sweep, so the
    # in-flight directories count too even though nothing may touch them — a caller
    # sizing a disk budget against a number that omits them would under-provision.
    #
    # Survivors are finished and cache well; in-flight directories are measured
    # uncached because they are the one case the cache cannot key on. A clone growing
    # under ``<run>/repos/`` never moves the run directory's own mtime, so a dispatch
    # that has been running longer than _SIZE_CACHE_MIN_QUIESCENT_SECONDS reads as
    # quiescent, gets cached, and then under-reports by everything it clones for the
    # rest of the TTL — which is exactly when the volume is filling fastest.
    def _measure(survivors: Iterable[Path]) -> int:
        if not measure_total_bytes:
            return 0
        return sum(_dir_size_bytes(d) for d in survivors) + sum(_dir_size_bytes(d, use_cache=False) for d in excluded)

    if not entries:
        return RunPruneStats(skipped_active=skipped_active, total_bytes=_measure(()))

    no_policy = keep is None and older_than_days is None and max_total_bytes is None
    if no_policy and not reclaim_repos:
        return RunPruneStats(
            kept=len(entries),
            skipped_active=skipped_active,
            total_bytes=_measure(d for d, _ in entries),
        )

    protected_failures: set[Path] = set()
    if keep_failed:
        for run_dir, _mtime in entries:  # already newest-first
            if len(protected_failures) >= keep_failed:
                break
            if _is_agent_run_dir(run_dir) and _run_failed(run_dir):
                protected_failures.add(run_dir)

    # ``is not None``, not truthiness: ``older_than_days=0.0`` means "nothing is too
    # new to delete", and the falsy guard would instead compute cutoff=0.0 while
    # ``keep_by_age`` below still fired for every directory (every mtime >= 0.0),
    # silently keeping everything forever and disabling the count rule entirely.
    cutoff = time.time() - (older_than_days * 86400) if older_than_days is not None else 0.0
    doomed: list[Path] = []
    survivors: list[Path] = []
    for i, (run_dir, mtime) in enumerate(entries):
        keep_by_count = keep is not None and i < keep
        keep_by_age = older_than_days is not None and mtime >= cutoff
        keep_by_failure = run_dir in protected_failures
        if no_policy or keep_by_count or keep_by_age or keep_by_failure:
            survivors.append(run_dir)
        else:
            doomed.append(run_dir)

    if max_total_bytes is not None:
        sizes = {d: _dir_size_bytes(d) for d in survivors}
        total = sum(sizes.values())
        # survivors is newest-first, so pop from the tail to evict oldest first.
        # Deliberately allowed to evict a protected failure: a hard ceiling that
        # any soft preference can veto is not a ceiling. Only rule 1 is absolute.
        while total > max_total_bytes and survivors:
            evicted = survivors.pop()
            total -= sizes[evicted]
            doomed.append(evicted)

    removed = 0
    freed_bytes = 0
    for run_dir in doomed:
        size = _dir_size_bytes(run_dir)
        if dry_run:
            removed += 1
            freed_bytes += size
            continue
        shutil.rmtree(run_dir, ignore_errors=True)
        # ignore_errors can leave a partial tree behind; only claim what actually went.
        if not run_dir.exists():
            removed += 1
            freed_bytes += size
        else:
            logger.warning("Could not fully remove run directory %s", run_dir)

    repos_reclaimed = 0
    if reclaim_repos and not dry_run:
        for run_dir in survivors:
            repos = run_dir / "repos"
            if not repos.is_dir():
                continue
            freed_bytes += reclaim_repos_cache(run_dir)
            # Count what actually went, not what was attempted — same rule the
            # ``removed`` counter above follows. ``reclaim_repos_cache`` warns and
            # returns 0 when the tree survives its ``rmtree``, and a metric claiming
            # caches were reclaimed while they sit on disk is precisely how the
            # job-boundary hook's no-op stayed invisible the first time.
            if not repos.exists():
                repos_reclaimed += 1

    return RunPruneStats(
        removed=removed,
        kept=len(survivors),
        freed_bytes=freed_bytes,
        skipped_active=skipped_active,
        total_bytes=_measure(survivors),
        repos_reclaimed=repos_reclaimed,
    )


def clean_runs(
    project_root: str | Path,
    *,
    workspace: str | Path | None = None,
    keep: int | None = None,
    older_than_days: float | None = None,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Remove old run_results directories by retention policy.

    Keeps the most recent *keep* runs OR runs newer than *older_than_days*.
    If both set, a run is kept if it satisfies EITHER condition.
    Returns (removed_count, kept_count).

    ``older_than_days=0`` means "nothing is too new to delete", so it keeps nothing
    on its own and lets *keep* decide.
    """
    root = require_project_root(str(project_root))
    os.environ["ABT_PROJECT_ROOT"] = str(root)
    if workspace is not None:
        os.environ["AGENT_WORKSPACE_DIR"] = str(Path(workspace).resolve())
    ctx = ProjectContext.from_root(root)
    ctx.apply_env()
    run_results = ctx.workspace / "target" / "run_results"
    stats = prune_run_results(
        run_results,
        keep=keep,
        older_than_days=older_than_days,
        dry_run=dry_run,
    )
    logger.info(
        "Cleaned %d run(s), kept %d under %s%s",
        stats.removed,
        stats.kept,
        run_results,
        " (dry-run)" if dry_run else "",
    )
    return stats.removed, stats.kept
