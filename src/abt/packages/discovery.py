"""Resolve installed package directories and resource paths under ``.abt_packages/``."""

from __future__ import annotations

import os
from pathlib import Path

from abt.packages.spec import load_package_manifest, package_python_id

_PACKAGES_DIRNAME = ".abt_packages"


def packages_base_dir(project_root: Path) -> Path:
    """Directory holding installed packages (one ``<package>/`` subdir each).

    Defaults to ``<project_root>/.abt_packages``. Set ``ABT_PACKAGES_DIR`` to
    place it on a path independent of the project root — e.g. a stable volume
    when the project root is a rotating git-sync symlink, so ``abt deps`` output
    survives a worktree rotation instead of vanishing with the old worktree.
    The override is a single project's package dir, not a shared cache: point
    each project at its own path.
    """
    override = os.environ.get("ABT_PACKAGES_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    # ``.absolute()`` (not ``.resolve()``): *project_root* may be a git-sync-managed symlink
    # that gets rotated/pruned mid-dispatch; every skill/tool/provider/macro path this
    # base dir feeds into must keep following the live symlink, not freeze onto one worktree.
    return project_root.absolute() / _PACKAGES_DIRNAME


def installed_package_roots(project_root: Path) -> list[Path]:
    base = packages_base_dir(project_root)
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name.lower())


def resolve_package_root_by_python_id(project_root: Path, python_id: str) -> Path | None:
    """Find ``.abt_packages/<dir>/`` whose manifest ``name`` matches *python_id* (underscore form)."""
    want = str(python_id or "").strip().replace("-", "_")
    if not want:
        return None
    for pr in installed_package_roots(project_root):
        manifest = load_package_manifest(pr)
        name = str(manifest.get("name") or pr.name).strip()
        if package_python_id(name) == want:
            return pr
    return None


def _safe_dir(p: Path) -> Path | None:
    return p if p.is_dir() else None


def package_tool_directories(project_root: Path) -> list[Path]:
    out: list[Path] = []
    for pr in installed_package_roots(project_root):
        d = _safe_dir(pr / "tools")
        if d:
            out.append(d)
    return out


def package_macro_directories(project_root: Path) -> list[Path]:
    out: list[Path] = []
    for pr in installed_package_roots(project_root):
        d = _safe_dir(pr / "macros")
        if d:
            out.append(d)
    return out


def package_provider_directories(project_root: Path) -> list[Path]:
    out: list[Path] = []
    for pr in installed_package_roots(project_root):
        d = _safe_dir(pr / "providers")
        if d:
            out.append(d)
    return out


def package_context_directory(project_root: Path, pkg: Path) -> Path | None:
    return _safe_dir(pkg / "context")


def package_skills_root(project_root: Path, pkg_dir_name: str) -> Path | None:
    """``skills/`` under a package folder named *pkg_dir_name* (directory name on disk)."""
    base = packages_base_dir(project_root) / pkg_dir_name / "skills"
    return _safe_dir(base)


def list_package_templates(project_root: Path) -> list[tuple[str, str, Path]]:
    """``(python_id, template_name, agent_md_path)`` for ``templates/<name>/agent.md``."""
    rows: list[tuple[str, str, Path]] = []
    for pr in installed_package_roots(project_root):
        manifest = load_package_manifest(pr)
        pid = package_python_id(str(manifest.get("name") or pr.name))
        tpl_root = pr / "templates"
        if not tpl_root.is_dir():
            continue
        for child in sorted(tpl_root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir():
                continue
            agent_md = child / "agent.md"
            if agent_md.is_file():
                rows.append((pid, child.name, agent_md))
    return rows


def provider_dirs_for_active_project(project_root: Path | None = None) -> list[Path]:
    """Package ``providers/`` dirs for the given root, or ``ABT_PROJECT_ROOT`` as fallback.

    Prefer passing *project_root* explicitly so concurrent projects on separate
    threads/async tasks do not observe each other's env-var writes.
    """
    root = (
        project_root.absolute()
        if project_root is not None
        else Path(os.environ.get("ABT_PROJECT_ROOT", ".")).absolute()
    )
    return package_provider_directories(root)


def parse_macros_dirs_env() -> list[Path]:
    raw = os.environ.get("ABT_MACROS_DIRS", "").strip()
    if not raw:
        return []
    # ``.absolute()`` (not ``.resolve()``): ``ProjectContext.apply_env()`` publishes
    # ``ABT_MACROS_DIRS`` as logical (git-sync-symlink-preserving) paths; resolving here
    # would pin runtime Jinja macro rendering to whichever worktree is live at render time.
    return [Path(p).expanduser().absolute() for p in raw.split(":") if p.strip()]


def safe_template_stem(name: str) -> str:
    s = str(name or "").strip()
    if not s or not all((c.isascii() and c.isalnum()) or c in "._-" for c in s):
        raise ValueError(f"Invalid template name {name!r}")
    return s


__all__ = [
    "installed_package_roots",
    "list_package_templates",
    "package_context_directory",
    "package_macro_directories",
    "package_provider_directories",
    "package_skills_root",
    "package_tool_directories",
    "packages_base_dir",
    "parse_macros_dirs_env",
    "resolve_package_root_by_python_id",
    "safe_template_stem",
]
