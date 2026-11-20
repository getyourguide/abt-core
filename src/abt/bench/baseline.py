"""Resolve the baseline side: the merge-base with the default branch, checked out in a temp worktree."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from abt.bench.loader import BENCHMARKS_DIR
from abt.exceptions import AbtError

#: Untracked files a project usually needs to compile and run (copied as symlinks into the worktree).
_LOCAL_ONLY = ("profiles.yaml", ".env", "vars.yaml", ".abt_packages")


@dataclass(frozen=True)
class GitState:
    repo_root: Path
    project_rel: Path
    branch: str
    head: str
    dirty: bool

    @property
    def label(self) -> str:
        return f"{self.branch} @ {self.head[:7]}" + (" + uncommitted" if self.dirty else "")


@dataclass(frozen=True)
class Baseline:
    ref: str
    sha: str
    how: str  # "merge-base" or "ref"

    @property
    def label(self) -> str:
        if self.sha.startswith(self.ref):  # `--against 2861b65`: the ref is already the commit
            return self.sha[:7]
        return f"{self.ref} @ {self.sha[:7]}" + (" (merge-base)" if self.how == "merge-base" else "")


def _git(cwd: Path, *args: str) -> str:
    # Fixed git subcommands; only refs/paths vary, and they're passed as separate argv entries.
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)  # noqa: S603, S607
    if proc.returncode != 0:
        raise AbtError(f"git {' '.join(args)} failed: {proc.stderr.strip()}", code="E_BENCH_GIT")
    return proc.stdout.strip()


def git_state(project_root: Path) -> GitState | None:
    """``None`` when *project_root* isn't inside a git repository."""
    try:
        repo_root = Path(_git(project_root, "rev-parse", "--show-toplevel")).resolve()
    except (AbtError, FileNotFoundError):
        return None
    rel = project_root.resolve().relative_to(repo_root)
    branch = _git(project_root, "rev-parse", "--abbrev-ref", "HEAD")
    head = _git(project_root, "rev-parse", "HEAD")
    dirty = bool(_git(project_root, "status", "--porcelain", "--", "."))
    return GitState(repo_root=repo_root, project_rel=rel, branch=branch, head=head, dirty=dirty)


def _default_branch(repo_root: Path) -> str:
    try:
        return _git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    except AbtError:
        pass
    for candidate in ("origin/main", "main", "origin/master", "master"):
        try:
            _git(repo_root, "rev-parse", "--verify", "--quiet", candidate)
            return candidate
        except AbtError:
            continue
    raise AbtError("cannot find the default branch; pass --against <ref>", code="E_BENCH_GIT")


def resolve_baseline(state: GitState, against: str | None) -> Baseline:
    if against:
        return Baseline(ref=against, sha=_git(state.repo_root, "rev-parse", f"{against}^{{commit}}"), how="ref")
    ref = _default_branch(state.repo_root)
    try:
        sha = _git(state.repo_root, "merge-base", "HEAD", ref)
    except AbtError as exc:
        raise AbtError(
            f"cannot find where this branch forked from {ref} (shallow clone? use fetch-depth: 0): {exc}",
            code="E_BENCH_GIT",
        ) from exc
    return Baseline(ref=ref.removeprefix("origin/"), sha=sha, how="merge-base")


def changed_benchmark_names(state: GitState, baseline: Baseline) -> set[str]:
    """Names (file stems) of benchmark files that differ from *baseline*, including new untracked ones."""
    folder = (state.project_rel / BENCHMARKS_DIR).as_posix()
    diff = _git(state.repo_root, "diff", "--name-only", baseline.sha, "--", folder)
    untracked = _git(state.repo_root, "ls-files", "--others", "--exclude-standard", "--", folder)
    return {Path(line).stem for line in [*diff.splitlines(), *untracked.splitlines()] if line}


@contextmanager
def baseline_worktree(state: GitState, baseline: Baseline, candidate_root: Path) -> Iterator[Path]:
    """Yield the baseline's project root inside a temporary detached worktree."""
    tmp = Path(tempfile.mkdtemp(prefix="abt-bench-"))
    wt = tmp / "wt"
    try:
        _git(state.repo_root, "worktree", "add", "--detach", "--quiet", str(wt), baseline.sha)
        project = wt / state.project_rel
        if not project.is_dir():
            raise AbtError(f"the project does not exist at {baseline.label}; use --no-baseline", code="E_BENCH_SHAPE")
        for name in _LOCAL_ONLY:
            src, dst = candidate_root / name, project / name
            if src.exists() and not dst.exists():
                dst.symlink_to(src.absolute())  # lexical: a git-sync root may rotate
        # Both sides run your benchmark file; the baseline's own (maybe older-format) ones must not fail its compile.
        shutil.rmtree(project / BENCHMARKS_DIR, ignore_errors=True)
        yield project
    finally:
        subprocess.run(  # noqa: S603
            ["git", "worktree", "remove", "--force", str(wt)],  # noqa: S607
            cwd=state.repo_root,
            capture_output=True,
            check=False,
        )
        shutil.rmtree(tmp, ignore_errors=True)


__all__ = ["Baseline", "GitState", "baseline_worktree", "git_state", "resolve_baseline"]
