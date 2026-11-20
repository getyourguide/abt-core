"""Build the per-invocation CompositeBackend for agent workspace routing."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from deepagents.backends import StateBackend
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import BackendProtocol

from abt.artifacts.context_files import current_run_contexts, write_context_files
from abt.artifacts.models import ContextResource
from abt.infra.io.atomic_write import atomic_dir
from abt.infra.io.workspace import context_dir_lock, workspace_dir_from_run_results_dir
from abt.log import get_logger
from abt.packages.workspace_routes import WorkspaceRoute
from abt.runtime.base import get_external_dir, get_package_root
from abt.runtime.project_runtime import project_runtime_var
from abt.skills.backend import SkillFilteringCompositeBackend
from abt.skills.paths import normalize_skill_source_virtual, virtual_skill_path_to_disk

_logger = get_logger(__name__)


_SNAPSHOT_RETRIES = 2

#: Prefixes :func:`build_agent_backend` always mounts (``/workspace/`` covers ``/workspace/context/``).
_BUILTIN_ROUTE_PREFIXES: tuple[str, ...] = ("/.agents/", "/external/", "/.remote/", "/workspace/")


def _contexts_of_this_run() -> tuple[ContextResource, ...] | None:
    """Contexts of the manifest this run was built from; ``None`` when no manifest is bound to it.

    A dispatch binds them explicitly (:data:`current_run_contexts`); ``AgentBuildTool.run_by_name`` already
    binds its project runtime, which carries the manifest it was built from.
    """
    bound = current_run_contexts.get()
    if bound is not None:
        return bound
    manifest = getattr(project_runtime_var.get(), "manifest", None)
    return tuple(manifest.contexts) if manifest is not None else None


def snapshot_context_for_run(run_results_dir: Path) -> Path | None:
    """Give the run its own copy of its context files.

    Returns the snapshot path if context files exist, None otherwise.
    Each agent run gets an isolated copy so reconcile/recompile cannot
    mutate files mid-run.

    When the run has a manifest bound (every ``abt run``/``dispatch``, SDK and API run) the copy is
    written from it. Otherwise it is copied from the shared target/context/, which
    is only right while nothing else compiles into the workspace.

    The shared copy retries once on failure (handles transient rmtree race during
    reconcile). Raises on persistent failure — running with stale
    shared context is worse than failing fast.
    """
    run_contexts = _contexts_of_this_run()
    if run_contexts is not None:
        if not run_contexts:
            return None
        snapshot_dir = run_results_dir / "_context"
        with atomic_dir(snapshot_dir) as staging:
            write_context_files(list(run_contexts), staging)
        return snapshot_dir
    workspace_dir = workspace_dir_from_run_results_dir(run_results_dir)
    with context_dir_lock:
        shared_context = (workspace_dir / "target" / "context").resolve()
        if not shared_context.is_dir():
            return None
        if not next((f for f in shared_context.rglob("*") if f.is_file()), None):
            return None
        snapshot_dir = run_results_dir / "_context"
        last_exc: OSError | None = None
        for attempt in range(_SNAPSHOT_RETRIES):
            if snapshot_dir.exists():
                shutil.rmtree(snapshot_dir, ignore_errors=True)
            try:
                shutil.copytree(shared_context, snapshot_dir, dirs_exist_ok=True)
                return snapshot_dir
            except OSError as exc:
                last_exc = exc
                _logger.warning(
                    "Context snapshot attempt %d/%d failed: %s",
                    attempt + 1,
                    _SNAPSHOT_RETRIES,
                    exc,
                )
        raise OSError(f"Failed to snapshot context after {_SNAPSHOT_RETRIES} attempts: {last_exc}") from last_exc


def skill_source_routes(
    sources: list[str],
    *,
    run_results_dir: Path,
    extra_routes: list[WorkspaceRoute] | None = None,
) -> list[WorkspaceRoute]:
    """Read-only mounts for skill *sources* no backend route serves (``paths.skills`` roots, packages).

    Without one, deepagents' ``SkillsMiddleware`` lists the source on the ``StateBackend``
    default and silently finds no skills.
    """
    covered = (*_BUILTIN_ROUTE_PREFIXES, *(wr.virtual_prefix for wr in extra_routes or ()))
    out: list[WorkspaceRoute] = []
    for source in sources:
        prefix = normalize_skill_source_virtual(source)
        if prefix.startswith(covered) or any(prefix.startswith(r.virtual_prefix) for r in out):
            continue
        disk = virtual_skill_path_to_disk(prefix, package_root=get_package_root(), run_results_dir=run_results_dir)
        if disk is not None and disk.is_dir():
            out.append(WorkspaceRoute(virtual_prefix=prefix, disk_path=disk, read_only=True))
    return out


def build_agent_backend(
    run_results_dir: Path,
    *,
    extra_routes: list[Any] | None = None,
    context_root: Path | None = None,
    skill_allowmap: dict[str, frozenset[str]] | None = None,
) -> SkillFilteringCompositeBackend:
    """Build a per-invocation CompositeBackend.

    Route table (longest-prefix wins; paths are real disk directories):
    - /.agents/   -> package .agents/        (local skills -- read-only, enforced)
    - /external/  -> project external/       (submodule skills -- read-only, enforced)
    - /workspace/context/ -> per-run context snapshot (read-only, isolated)
    - /workspace/ -> run_results_dir         (scratch space -- read-write)
    - everything else -> ephemeral StateBackend in agent state

    Package-declared *extra_routes* (e.g. /workspace/repos/ from abt-git-tools) are
    mounted before the catch-all /workspace/ route so longer prefixes win.

    Parameters
    ----------
    context_root:
        Explicit context directory to mount at /workspace/context/.
        When None, falls back to shared <workspace>/target/context/.
        Pass the return value of :func:`snapshot_context_for_run` for
        per-run isolation.
    skill_allowmap:
        Skill roots -> allowed child skill dirs; ``ls`` hides the rest (see
        :class:`~abt.skills.backend.SkillFilteringCompositeBackend`).
    """
    package_root = get_package_root()
    external_dir = get_external_dir()
    workspace_dir = workspace_dir_from_run_results_dir(run_results_dir)
    if context_root is None:
        context_root = (workspace_dir / "target" / "context").resolve()
    materialized_skills_root = (workspace_dir / "target" / "skills").resolve()
    materialized_skills_root.mkdir(parents=True, exist_ok=True)
    routes: dict[str, BackendProtocol] = {
        "/.agents/": FilesystemBackend(root_dir=str(package_root / ".agents"), virtual_mode=True),
        "/external/": FilesystemBackend(root_dir=str(external_dir), virtual_mode=True),
        "/.remote/": FilesystemBackend(root_dir=str(materialized_skills_root), virtual_mode=True),
        "/workspace/context/": FilesystemBackend(
            root_dir=str(context_root),
            virtual_mode=True,
        ),
    }
    for wr in extra_routes or ():
        if wr.virtual_prefix == "/workspace/":
            continue  # the unconditional catch-all below always wins this exact prefix anyway
        wr.disk_path.mkdir(parents=True, exist_ok=True)
        # ``.absolute()``, not ``.resolve()``: keep a git-sync symlinked project root logical.
        routes[wr.virtual_prefix] = FilesystemBackend(root_dir=str(wr.disk_path.absolute()), virtual_mode=True)
    routes["/workspace/"] = FilesystemBackend(root_dir=str(run_results_dir), virtual_mode=True)
    return SkillFilteringCompositeBackend(
        default=StateBackend(),
        artifacts_root="/workspace/",
        routes=routes,
        skill_allowmap=skill_allowmap,
    )
