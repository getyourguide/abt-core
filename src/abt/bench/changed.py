"""``abt bench --changed-only``: which benchmarks can be skipped because nothing they use changed.

The two compiled sides already exist, so this compares their source files. A changed file only
counts as unrelated when it belongs to an agent outside the workflow's delegation closure, or to
another workflow. Everything else (skills, context, tools, packages, ``abt.yaml``, the lockfile)
counts as a change: a wrongly skipped benchmark hides a regression, a wrongly run one only costs tokens.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from abt.artifacts import WritableManifest
from abt.artifacts.partial_parse import source_file_hashes
from abt.bench.loader import BENCHMARKS_DIR
from abt.bench.models import Benchmark

#: Pin the versions of what the agents run on; the compile hashes don't cover them.
_LOCKFILES = ("uv.lock", "abt_packages.lock.yml")


def _hashes(root: Path, repo_levels: int) -> dict[str, str]:
    """Source file hashes, plus the lockfiles in the project folder and in the *repo_levels* folders above it."""
    root = root.resolve()  # the hashes resolve each file's symlinks, so a root under one (macOS /tmp) breaks keys
    hashes = source_file_hashes(root)
    for level, folder in enumerate([root, *root.parents][: repo_levels + 1]):
        for name in _LOCKFILES:
            if (folder / name).is_file():
                hashes[f"{'../' * level}{name}"] = hashlib.sha256((folder / name).read_bytes()).hexdigest()
    return hashes


def changed_paths(candidate_root: Path, baseline_root: Path, *, repo_levels: int = 0) -> set[str]:
    """Source files (relative to the project root) added, removed or edited between the two checkouts.

    *repo_levels* is how many folders the project sits below the repository root, where a lockfile may live.
    """
    ours, theirs = _hashes(candidate_root, repo_levels), _hashes(baseline_root, repo_levels)
    differs = {path for path in ours.keys() & theirs.keys() if ours[path] != theirs[path]}
    changed = differs | ours.keys() ^ theirs.keys()
    # The baseline's own benchmark files are removed from its checkout, so they would all look new; bytecode
    # exists only in a checkout that has run Python, never in the fresh baseline worktree.
    parts = [(p, Path(p).parts) for p in changed]
    return {Path(p).as_posix() for p, pp in parts if pp[:1] != (BENCHMARKS_DIR,) and "__pycache__" not in pp}


def _closure(manifest: WritableManifest, workflow_name: str) -> frozenset[str]:
    from abt.selector import full_upstream_closure, parent_map_from_manifest
    from abt.workflows import workflow_agent_names

    workflow = manifest.workflows.get(workflow_name)
    if workflow is None:
        return frozenset()
    parents = parent_map_from_manifest(manifest)
    nodes = [n for n in workflow_agent_names(workflow) if n in manifest.agents]
    return frozenset(a for node in nodes for a in full_upstream_closure(node, parents))


def _unrelated_paths(manifest: WritableManifest, workflow_name: str) -> dict[str, bool]:
    """``{source path: True when every agent and workflow defined there is outside this workflow}``.

    A file can define several agents (a Python module) or workflows; it is unrelated only when none of them is.
    """
    closure = _closure(manifest, workflow_name)
    unrelated: dict[str, bool] = {}
    owners = [(a.source_path, name not in closure) for name, a in manifest.agents.items()]
    owners += [(w.source_path, name != workflow_name) for name, w in manifest.workflows.items()]
    for source_path, outside in owners:
        path = Path(source_path).as_posix()
        unrelated[path] = unrelated.get(path, True) and outside
    return unrelated


def uses_changed_files(
    bench: Benchmark,
    candidate: WritableManifest,
    baseline: WritableManifest,
    changed: set[str],
    changed_benchmarks: set[str],
) -> bool:
    """True when the benchmark file or anything its workflow uses differs between the two sides."""
    if bench.name in changed_benchmarks:
        return True
    sides = [_unrelated_paths(m, bench.workflow) for m in (candidate, baseline)]
    for path in changed:
        # A file is only unrelated when every side that knows it says so; a side that doesn't know it can't clear it.
        verdicts = [side[path] for side in sides if path in side]
        if not verdicts or not all(verdicts):
            return True
    return False


__all__ = ["changed_paths", "uses_changed_files"]
