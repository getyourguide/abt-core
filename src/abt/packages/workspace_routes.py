"""Package-declared virtual filesystem mounts for agent workspaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from abt.infra.module_loader import load_module_from_path
from abt.packages.discovery import installed_package_roots


def normalize_virtual_prefix(prefix: str) -> str:
    """Normalize to ``/prefix/`` for stable route matching and permission globs."""
    p = prefix.strip()
    if not p.startswith("/"):
        p = f"/{p}"
    if ".." in p.split("/"):
        raise ValueError(f"virtual_prefix must not contain '..': {prefix!r}")
    if not p.endswith("/"):
        p = f"{p}/"
    return p


@dataclass(frozen=True)
class WorkspaceRoute:
    """A package-declared filesystem mount into the agent virtual workspace.

    ``write_protected`` lists globs relative to ``virtual_prefix`` that stay unwritable on a writable mount, for
    paths whose content the package later executes (for example a clone's ``.git``).
    """

    virtual_prefix: str
    disk_path: Path
    read_only: bool = False
    promoting_tools: frozenset[str] = field(default_factory=frozenset)
    write_protected: tuple[str, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "virtual_prefix", normalize_virtual_prefix(self.virtual_prefix))


def collect_workspace_routes(project_root: Path, workspace_dir: Path) -> list[WorkspaceRoute]:
    """Scan installed packages for ``workspace_routes.py`` declarations.

    Each package may provide a module with::

        def get_routes(workspace_dir: Path) -> list[WorkspaceRoute]: ...
    """
    routes: list[WorkspaceRoute] = []
    for pr in installed_package_roots(project_root):
        mod_path = pr / "workspace_routes.py"
        if not mod_path.is_file():
            continue
        mod = load_module_from_path(
            mod_path,
            module_prefix=f"_abt_ws_routes_{pr.name}",
            module_kind="workspace_routes",
        )
        getter = getattr(mod, "get_routes", None)
        if callable(getter):
            routes.extend(getter(workspace_dir))
    return routes


def needs_filesystem_middleware(tools: list[object], routes: list[WorkspaceRoute]) -> bool:
    """True when any resolved tool name matches a route's ``promoting_tools``."""
    all_promoting = frozenset().union(*(wr.promoting_tools for wr in routes))
    if not all_promoting:
        return False
    return any(getattr(t, "name", None) in all_promoting for t in tools)


def resolve_filesystem_middleware(
    *,
    role: str,
    declared_tools: list[object],
    workspace_routes: list[WorkspaceRoute],
    expose_fs_tools: bool | None,
) -> tuple[bool, bool]:
    """Return ``(mount_middleware, surface_fs_tools_to_model)``."""
    needs_fs = needs_filesystem_middleware(declared_tools, workspace_routes)
    if not needs_fs:
        return False, False
    surface = expose_fs_tools if expose_fs_tools is not None else (role == "supervisor")
    return True, surface
