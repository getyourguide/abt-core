"""Per-run workspace directory context.

The workspace base directory owns ``target/``.  The orchestrator sets
``agent_run_dir_var`` to ``target/run_results/<run_id>/`` before invoking an
agent, so every agent invocation is isolated to its own subdirectory.

``get_agent_run_dir()`` is the single choke point: all runtime code that needs
the current run's physical root should call it instead of reading environment
variables or computing paths independently.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from abt.infra.io.private_files import ensure_private_dir
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.exceptions import AbtError

logger = get_logger(__name__)

#: Held while ``target/context`` is rebuilt and while a run snapshots it, so overlapping runs (``abt watch``)
#: never copy a half-rebuilt directory.
context_dir_lock = threading.Lock()

# Set by the orchestrator to <run_results_root>/<run_id>/ before each agent
# invocation and reset afterward.  Replaces the former pair of
# run_results_dir_var + mcp_offload_run_id_var.
agent_run_dir_var: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "agent_run_dir",
    default=None,
)

# Set by the workflow executor to the *top-level* workflow run_id once, before
# any of its nodes execute, and left unset across that workflow run's node
# iterations/retries (unlike agent_run_dir_var, which gets a fresh per-iteration
# value). Intentionally separate from agent_run_dir_var: that var is the general
# per-run isolation choke point (mcp_outputs/, arbitrary agent-written files) and
# must stay per-dispatch — this one exists solely so a narrow slice of code (the
# git-tools repo worktree cache) can key off "same workflow run" instead of "same
# dispatch", so a retried node doesn't have to re-clone repos a sibling/earlier
# iteration already checked out.
workflow_run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "workflow_run_id",
    default=None,
)

#: A registration older than this is treated as leaked, not live. Modelled on the
#: Redis PEL's ``--reclaim-idle-seconds`` and a Kubernetes ``Lease``'s renewTime:
#: expire the holder rather than trusting it to release. Generous on purpose —
#: this is a backstop against a missed unregister, not a run-duration limit.
_REGISTRATION_MAX_AGE_SECONDS = 24 * 3600

# Run directories currently being written by this process. The retention sweep
# (``abt.commands.clean.prune_run_results``) consults this so it can never delete
# a run that is still in flight. A contextvar cannot serve this purpose: the sweep
# runs in its own asyncio task and cannot see another task's contextvar values.
#
# Refcounted rather than a plain set: the same directory can legitimately be
# registered twice (a workflow run dir re-entered by a retried node), and a plain
# ``discard`` on the first exit would unprotect a still-live directory.
#
# Value is (refcount, most_recent_registration_monotonic). Without the timestamp,
# any code path that skips its unregister — an early return slipped between
# agent_run.py's register and finalize_agent_workspace_run's release — would make
# that directory permanently unprunable, with no symptom until the disk fills.
#
# ponytail: process-global, guarded by a plain lock — the only writers are run
# start/finish, a handful of events per minute. Shard it if that ever changes.
_active_run_dirs: dict[Path, tuple[int, float]] = {}
_active_run_dirs_lock = threading.Lock()

#: The registry above is invisible to other processes, so a second ``abt`` invocation sharing the workspace
#: (``abt clean`` wiping ``target/``) would delete a live run. Each registration therefore also
#: leaves a marker at ``target/.inflight/<run_dir.name>``. It sits beside ``run_results/`` rather than in it
#: or in the run dir: consumers treat every entry of ``run_results/`` as a run, and the run dir is the agent's
#: file workspace. A marker older than ``_REGISTRATION_MAX_AGE_SECONDS`` is ignored, so a SIGKILLed run does
#: not protect its directory forever and no PID probe is needed. Nothing refreshes a marker mid-run, so a
#: single run longer than that loses its protection, as it does in the in-process registry.
INFLIGHT_MARKER_DIRNAME = ".inflight"


def _inflight_marker(run_dir: Path) -> Path | None:
    """Marker path for a ``target/run_results/<name>`` dir; ``None`` for any other layout (``target/`` never wipes it)."""
    run_results = run_dir.parent
    if run_results.name != "run_results" or run_results.parent.name != "target":
        return None
    return run_results.parent / INFLIGHT_MARKER_DIRNAME / run_dir.name


@contextlib.contextmanager
def target_lock(target: Path) -> Iterator[None]:
    """Serialise a ``target/`` reset against run-dir creation and marking, across processes.

    Without it a reset reads the markers, a run then creates its directory and marker, and the reset deletes
    both: the marker snapshot is stale by the time it is acted on. The advisory lock is taken on the directory
    holding *target* (the workspace), not on a file: that directory outlives the wipe, so no lock file has to
    be created, cleaned up or kept outside the tree. Best effort: with no ``flock`` (Windows) or a workspace
    that cannot be opened this logs and proceeds unlocked, as the markers alone still cover the common case.
    """
    fd: int | None = None
    if sys.platform != "win32":
        try:
            fd = os.open(target.parent, os.O_RDONLY)
        except OSError as exc:
            logger.warning("Could not lock %s, proceeding unlocked: %s", target.parent, exc)
    if fd is None:
        yield
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor drops the flock


def inflight_run_names(target: Path) -> frozenset[str]:
    """Names of ``target/run_results/<name>/`` directories some live process has registered, in any process."""
    markers = target / INFLIGHT_MARKER_DIRNAME
    if markers.is_symlink():
        return frozenset()  # never trust a marker dir that points outside ``target/``
    cutoff = time.time() - _REGISTRATION_MAX_AGE_SECONDS
    names: set[str] = set()
    try:
        for marker in markers.iterdir():
            try:
                if marker.stat().st_mtime >= cutoff:
                    names.add(marker.name)
            except OSError:
                continue
    except OSError:
        return frozenset()
    return frozenset(names)


def _mark_inflight(run_dir: Path, *, mkdir: bool = False) -> None:
    resolved = run_dir.resolve()
    marker = _inflight_marker(resolved)
    if marker is None:
        if mkdir:
            run_dir.mkdir(parents=True, exist_ok=True)
        return
    with target_lock(marker.parent.parent):
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        except OSError as exc:
            # Losing the cross-process guard must never fail the run it protects.
            logger.warning("Could not mark %s in-flight: %s", resolved, exc)
        if mkdir:
            run_dir.mkdir(parents=True, exist_ok=True)


def create_run_dir(run_dir: Path) -> None:
    """``mkdir -p`` *run_dir* and mark it in flight in one step a ``target/`` reset cannot split.

    A run is registered only after its directory exists and logging is attached; a reset landing in
    between would find no marker and delete the directory out from under it.
    """
    _mark_inflight(run_dir, mkdir=True)


def register_active_run_dir(run_dir: Path) -> Path:
    """Mark *run_dir* in-use so the retention sweep skips it. Returns the resolved path.

    Re-registering refreshes the claim's age, so a long workflow re-entering its
    own directory cannot age itself out mid-run.
    """
    resolved = run_dir.resolve()
    with _active_run_dirs_lock:
        count, _ = _active_run_dirs.get(resolved, (0, 0.0))
        _active_run_dirs[resolved] = (count + 1, time.monotonic())
    _mark_inflight(resolved)
    return resolved


def unregister_active_run_dir(run_dir: Path) -> None:
    """Drop one reference to *run_dir*. Never raises on an unbalanced call."""
    resolved = run_dir.resolve()
    with _active_run_dirs_lock:
        count, registered_at = _active_run_dirs.get(resolved, (0, 0.0))
        if count > 1:
            _active_run_dirs[resolved] = (count - 1, registered_at)
            return
        _active_run_dirs.pop(resolved, None)
        marker = _inflight_marker(resolved)
        if marker is None:
            return
        # Inside the lock: unlinking after releasing it can delete the marker a concurrent
        # re-registration just refreshed, leaving a live directory unprotected.
        try:
            marker.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not clear the in-flight marker for %s: %s", resolved, exc)


def active_run_dirs(
    *,
    max_age_seconds: float | None = _REGISTRATION_MAX_AGE_SECONDS,
) -> frozenset[Path]:
    """Resolved paths of run directories in flight in this process.

    Registrations older than *max_age_seconds* are dropped from the registry and
    logged once: a claim that stale means somebody's unregister never ran, and
    honouring it forever would quietly defeat retention. Pass ``None`` to see the
    raw registry (and to leave it untouched).
    """
    now = time.monotonic()
    with _active_run_dirs_lock:
        if max_age_seconds is None:
            return frozenset(_active_run_dirs)
        live: set[Path] = set()
        stale: list[Path] = []
        for path, (_count, registered_at) in _active_run_dirs.items():
            if (now - registered_at) > max_age_seconds:
                stale.append(path)
            else:
                live.add(path)
        # Evict rather than just skip: a leaked entry is never coming back, and
        # leaving it in place re-logs the same warning on every sweep forever and
        # grows the registry without bound. A late unregister still no-ops safely.
        for path in stale:
            _active_run_dirs.pop(path, None)
    for path in stale:
        logger.warning(
            "Run directory %s has been registered as in-flight for over %.0fs — treating it as "
            "leaked and eligible for retention. This means an unregister was skipped somewhere.",
            path,
            max_age_seconds,
        )
    return frozenset(live)


def _project_root_for_workspace() -> Path:
    """Match :func:`abt.runtime.base.get_project_root` without importing runtime."""
    raw = os.environ.get("ABT_PROJECT_ROOT")
    if raw:
        # ``.absolute()`` keeps a symlinked root logical (git-sync rotation safe).
        return Path(raw).absolute()
    return Path.cwd().absolute()


def _ensure_run_results_writable(path: Path) -> Path:
    """Create ``path`` if needed and verify it is writable; raise if not."""
    path = path.resolve()
    try:
        ensure_private_dir(path.parent)
        ensure_private_dir(path)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot create run-results directory {path}: {exc}. "
            "Set AGENT_WORKSPACE_DIR to a writable workspace location or fix permissions."
        ) from exc
    probe = path / ".abt_run_results_write_probe"
    try:
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write to run-results directory {path}: {exc}. "
            "Set AGENT_WORKSPACE_DIR to a writable workspace location or fix permissions."
        ) from exc
    return path


def _resolve_workspace_base_dir() -> Path:
    from abt.contracts.workspace import resolve_agent_workspace_dir

    return resolve_agent_workspace_dir(project_root=_project_root_for_workspace())


def _resolve_default_run_results_dir() -> Path:
    """Resolve run-results dir from environment when no orchestrator ContextVar is set."""
    workspace_base = _resolve_workspace_base_dir()
    return _ensure_run_results_writable(workspace_base / "target" / "run_results")


def get_run_results_dir() -> Path:
    """Return the shared run-results root (``target/run_results/``).

    This returns the *parent* directory that contains per-run subdirectories.
    Most runtime code should call :func:`get_agent_run_dir` instead, which
    returns the isolated subdirectory for the current invocation.
    """
    return _resolve_default_run_results_dir()


def get_agent_run_dir() -> Path:
    """Return the per-run directory for the current agent invocation.

    When the orchestrator is active it sets :data:`agent_run_dir_var` to
    ``target/run_results/<run_id>/`` before calling into the agent.  This
    function returns that value (resolved to an absolute path).

    Falls back to :func:`get_run_results_dir` for SDK callers that construct
    agents manually without going through the orchestrator.
    """
    explicit = agent_run_dir_var.get()
    if explicit is not None:
        return explicit.resolve()
    return get_run_results_dir()


def get_repos_root() -> Path:
    """Return the directory git-tools clone/read/search operations should use.

    Single choke point for BOTH the ``git_clone`` tool (``repo_clone.py``) and the
    read/investigation tools (``git_repo_search``/``git_file_read``/``git_dir_list``/etc. in
    ``tool_exec.py``) — they must always agree on this path, or a node other than
    the one that ran ``git_clone`` can't find the repo it just checked out.

    When :data:`workflow_run_id_var` is set (dispatched as part of a workflow),
    scoped to the top-level workflow run instead of the per-node-iteration
    :func:`get_agent_run_dir`: a retried/re-dispatched node would otherwise get an
    empty ``repos/`` dir and have to re-clone every repo a sibling/earlier
    iteration in the same workflow run already checked out. Falls back to
    :func:`get_agent_run_dir` (today's fully-isolated-per-dispatch behavior) for a
    bare ``abt run`` outside a workflow, where there is no coarser "same run"
    grouping to key off.
    """
    workflow_run_id = workflow_run_id_var.get()
    if workflow_run_id:
        from abt.infra.io.path_sanitize import safe_path_segment

        return get_run_results_dir() / safe_path_segment(workflow_run_id) / "repos"
    return get_agent_run_dir() / "repos"


def run_results_dir_from_workspace(workspace: str | Path | None) -> Path | None:
    """``<workspace>/target/run_results`` when *workspace* is set; else ``None`` (orchestrator default)."""
    if workspace is None:
        return None
    if isinstance(workspace, str) and not workspace.strip():
        return None
    # ``.absolute()`` (not ``.resolve()``): ``workflow_phase.py``'s ``run_workflow_dispatch``
    # computes this once and caches the result for reuse across the whole (potentially long) dispatch —
    # resolving here would collapse the git-sync symlink onto whichever worktree is live at
    # bootstrap time, ENOENT-ing once that worktree is later rotated away.
    return Path(workspace).absolute() / "target" / "run_results"


def workspace_dir_from_run_results_dir(run_results_dir: Path) -> Path:
    """Resolve the workspace base directory that owns ``target/`` from *run_results_dir*.

    Default layout: ``<workspace>/target/run_results`` → workspace is the grandparent.
    If that pattern does not match (custom run_results path), fall back to
    ``AGENT_WORKSPACE_DIR`` or ``ABT_PROJECT_ROOT`` when set, matching CLI bootstrap.
    """
    # ``.absolute()`` (not ``.resolve()``): the returned workspace_dir is cached for the life
    # of a run (e.g. ``PreparedWorkspace.workspace_dir``), which can span multiple git-sync
    # rotations for a single long-running node — resolving would freeze it onto whichever
    # worktree is live right now. Name-matching below is lexical, so it doesn't need symlinks
    # resolved.
    rr = run_results_dir.absolute()
    cur: Path | None = rr
    while cur is not None and cur != cur.parent:
        if cur.name == "run_results" and cur.parent.name == "target":
            return cur.parent.parent
        cur = cur.parent
    from abt.contracts.workspace import get_agent_workspace_override

    ws_override = get_agent_workspace_override()
    if ws_override is not None:
        return ws_override
    env_ws = os.environ.get("AGENT_WORKSPACE_DIR")
    if env_ws:
        return Path(env_ws).expanduser().resolve()
    env_root = os.environ.get("ABT_PROJECT_ROOT")
    if env_root:
        return Path(env_root).absolute()
    return rr


def _is_reachable(path: Path) -> bool:
    """Whether *path* exists and can be looked at; a stat that is itself denied counts as no, so the caller climbs."""
    try:
        return path.exists()
    except OSError:
        return False


def workspace_write_error(exc: OSError) -> AbtError | None:
    """A typed error for an OSError caused by an unwritable ``target/`` or ``logs/``; ``None`` for any other.

    Every command writes its compiled output, run results and log under the workspace, so one unwritable
    directory (a read-only mount, another user's checkout) otherwise surfaces as a raw traceback.
    """
    import errno

    from abt.contracts.workspace import resolve_agent_workspace_dir
    from abt.exceptions import RuntimeExecutionError

    if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS) or not exc.filename:
        return None
    workspace = resolve_agent_workspace_dir(project_root=os.environ.get("ABT_PROJECT_ROOT") or Path.cwd())
    path = Path(os.fsdecode(exc.filename)).absolute()
    if not any(path.is_relative_to(workspace / name) for name in ("target", "logs")):
        return None
    # Creating target/ or logs/ itself is what failed: name it, not the workspace above it.
    roots = (workspace / "target", workspace / "logs")
    unwritable = path if path in roots else path.parent
    while unwritable not in roots and not _is_reachable(unwritable) and unwritable != unwritable.parent:
        # mkdir(parents=True) reports the deepest path it tried; the directory to fix is the nearest one that exists.
        unwritable = unwritable.parent
    return RuntimeExecutionError(
        f"Cannot write to {unwritable}: {exc.strerror.lower() if exc.strerror else 'not writable'}.",
        code="E_WORKSPACE_NOT_WRITABLE",
        hint=(
            f"abt writes compiled output, run results and logs under {workspace}. "
            "Make that directory writable, or point AGENT_WORKSPACE_DIR at one that is."
        ),
        exit_code=1,
    )
