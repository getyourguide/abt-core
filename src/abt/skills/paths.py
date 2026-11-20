"""Pure path logic for normalizing YAML ``skills:`` entries (no Deep Agents imports).

Deep Agents discovers skills by listing **immediate child directories** of each
source path. Leaf folders that contain ``SKILL.md`` directly must be rewritten
to their parent path plus an allowlist of permitted child names.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from abt.infra.io.path_resolution import logical_normpath
from abt.log import get_logger

logger = get_logger(__name__)


def _escapes_root_via_symlink(candidate: Path, root: Path) -> bool:
    """True if a symlink *inside* the tree makes *candidate* physically escape *root*.

    Checked separately from the (lexical-only, git-sync-rotation-safe) ``relative_to``
    containment check above/below: this uses ``.resolve()`` purely as a one-shot, immediate
    validation (its result is discarded, never returned or cached), so it isn't subject to
    the git-sync rotation hazard — it only guards against a malicious/misconfigured symlink
    checked into the skills tree pointing outside ``package_root``.
    """
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return True
    return False


def normalize_skill_source_virtual(path: str) -> str:
    """Return a stable virtual path with leading ``/`` and trailing ``/`` (except root)."""
    v = path.strip()
    if not v.startswith("/"):
        v = "/" + v
    v = v.rstrip("/")
    if not v:
        return "/"
    return f"{v}/"


def virtual_skill_path_to_disk(virtual: str, *, package_root: Path, run_results_dir: Path) -> Path | None:
    """Map a virtual skill path to an absolute disk path, or ``None`` if unsupported.

    Local paths (anything not matching one of the special namespaces below) are resolved
    relative to *package_root* — this is what lets a ``skills:`` entry in an agent point at
    any directory configured via ``paths.skills`` in ``abt.yaml`` (default ``.abt/skills``,
    but any project-relative path(s) are supported).
    """
    v = virtual.strip()
    if not v.startswith("/"):
        v = "/" + v
    v = v.rstrip("/")
    if v.startswith("/workspace"):
        rel = v[len("/workspace") :].lstrip("/")
        return run_results_dir / rel if rel else run_results_dir
    if v == "/.remote" or v.startswith("/.remote/"):
        rel = v[len("/.remote") :].lstrip("/")
        if not rel:
            return None
        from abt.infra.io.workspace import workspace_dir_from_run_results_dir

        workspace = workspace_dir_from_run_results_dir(run_results_dir)
        return workspace / "target" / "skills" / rel
    if v.startswith("/.packages/"):
        tail = v[len("/.packages/") :].lstrip("/")
        parts = tail.split("/")
        if len(parts) < 2 or parts[1] != "skills":
            return None
        pkg_dir_name = parts[0]
        rest = "/".join(parts[2:]).strip("/")
        from abt.packages.discovery import packages_base_dir

        base = logical_normpath(packages_base_dir(package_root) / pkg_dir_name / "skills")
        try:
            if rest:
                candidate = logical_normpath(base / rest)
                candidate.relative_to(base)
                if _escapes_root_via_symlink(candidate, base):
                    return None
                return candidate
            return base
        except ValueError:
            return None

    # Generic local case: resolve project-relative, contained within package_root. This is
    # what makes any ``paths.skills`` root(s) configured in abt.yaml (not just ``.agents/``)
    # work for agent ``skills:`` entries — the entry is simply the path from project root.
    rel = v.lstrip("/")
    if not rel:
        return None
    root = logical_normpath(package_root)
    candidate = logical_normpath(root / rel)
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if _escapes_root_via_symlink(candidate, root):
        return None
    return candidate


def skill_name_matches(name: str, *, skill_roots: list[Path], package_root: Path) -> list[str]:
    """Virtual paths of the skill dirs called *name* under the ``paths.skills`` roots, in root order."""
    root = logical_normpath(package_root)
    out: list[str] = []
    for skills_root in skill_roots:
        try:
            rel = logical_normpath(skills_root).relative_to(root).as_posix()
        except ValueError:
            continue
        if _is_leaf_skill_dir(skills_root / name):
            out.append(normalize_skill_source_virtual(f"{rel}/{name}" if rel != "." else name))
    return out


def expand_skill_name(entry: str, *, skill_roots: list[Path], package_root: Path, run_results_dir: Path) -> str:
    """Rewrite a bare skill name (``investigate-mc-alerts``) to its path under ``paths.skills``.

    An entry that already resolves as a path wins, so ``skills: [team_skills]`` still selects that
    root. A name matching no skill, or more than one, is returned unchanged for the caller to report.
    """
    name = entry.strip().strip("/")
    if not name or "/" in name or name.startswith(".") or "(" in name:
        return entry
    disk = virtual_skill_path_to_disk(f"/{name}", package_root=package_root, run_results_dir=run_results_dir)
    if disk is not None and disk.is_dir():
        return entry
    matches = skill_name_matches(name, skill_roots=skill_roots, package_root=package_root)
    return matches[0] if len(matches) == 1 else entry


def _has_skill_subdirs(disk: Path) -> bool:
    if not disk.is_dir():
        return False
    try:
        for child in disk.iterdir():
            if child.is_dir() and (child / "SKILL.md").is_file():
                return True
    except OSError:
        return False
    return False


def _is_leaf_skill_dir(disk: Path) -> bool:
    return disk.is_dir() and (disk / "SKILL.md").is_file()


def normalize_skill_sources(
    virtual_paths: list[str],
    *,
    package_root: Path,
    run_results_dir: Path,
) -> tuple[list[str], dict[str, frozenset[str]] | None]:
    """Expand leaf skill folders into parent sources plus an optional name allowlist.

    Returns:
        ``(sources, allowlist)``: ``create_deep_agent(..., skills=sources)`` plus the per-source
        child dirs that agent may see (enforced by the backend ``ls`` and ``AbtSkillsMiddleware``).
    """
    parent_full: set[str] = set()
    parent_partial: dict[str, set[str]] = {}

    for raw in virtual_paths:
        virt = raw.strip()
        if not virt.startswith("/"):
            virt = "/" + virt
        disk = virtual_skill_path_to_disk(virt, package_root=package_root, run_results_dir=run_results_dir)
        if disk is None:
            logger.warning(
                "Skill path %r could not be resolved to a directory under the project "
                "(check paths.skills in abt.yaml, or /external/, /.remote/, /workspace/) — skipping",
                raw,
            )
            continue
        if not disk.exists():
            logger.warning("Skill path %r resolves to missing disk path %s — skipping", raw, disk)
            continue

        if _is_leaf_skill_dir(disk):
            parent_virt = normalize_skill_source_virtual(str(PurePosixPath(virt.rstrip("/")).parent))
            parent_partial.setdefault(parent_virt, set()).add(disk.name)
        elif _has_skill_subdirs(disk):
            parent_full.add(normalize_skill_source_virtual(virt))
        else:
            logger.warning(
                "Skill path %r is not a skill leaf (no SKILL.md) nor a skills root "
                "(no child dirs with SKILL.md) — skipping",
                raw,
            )

    norm_full = {normalize_skill_source_virtual(p) for p in parent_full}
    for key in list(parent_partial.keys()):
        if normalize_skill_source_virtual(key) in norm_full:
            del parent_partial[key]

    sources_set = set(norm_full) | set(parent_partial.keys())
    sources = sorted(sources_set)

    allowlist: dict[str, frozenset[str]] | None = None
    if parent_partial:
        allowlist = {k: frozenset(v) for k, v in parent_partial.items()}

    return sources, allowlist


def filter_skill_dir_paths_by_allowlist(
    source_path: str,
    skill_dirs: list[str],
    allowmap: dict[str, frozenset[str]] | None,
) -> list[str]:
    """Keep only immediate child skill directories allowed for this source root."""
    if not allowmap:
        return skill_dirs
    key = normalize_skill_source_virtual(source_path)
    allowed = allowmap.get(key)
    if allowed is None:
        return skill_dirs
    return [p for p in skill_dirs if PurePosixPath(p.rstrip("/")).name in allowed]
