"""Load a compiled manifest from ``--manifest PATH`` (``abt run`` / ``abt dispatch``) without compiling."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from abt.exceptions import AbtError

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


def load_manifest_file(
    manifest_file: str,
    project_root: str,
    *,
    target: str | None,
    profiles_dir: str | None,
    cli_vars: dict | None = None,
) -> tuple[WritableManifest, Path, dict, Path | None]:
    """Load *manifest_file* and activate the project's profile; never runs bootstrap.

    Returns ``(manifest, root, merged_template_vars, providers_dir)``. ``merged_template_vars`` is
    ``vars.yaml`` + ``abt.yaml`` ``vars:`` overlaid with *cli_vars* (CLI wins), the same precedence as
    the bootstrap path. The manifest replaces discovery and compile, not the project: the run still imports
    the project's ``tools/`` and reads its skills and ``profiles.yaml``, so *project_root* must be a checkout
    (the flag resolution that runs before this requires ``abt.yaml``). The manifest's compiled
    ``project_config`` is the active config (``abt.yaml`` is only read for template vars); a broken profile
    fails here instead of later at run time. A missing ``profiles.yaml`` is fine
    (:func:`~abt.runtime_context.safe_activate_project`).
    """
    from abt.artifacts import load_manifest
    from abt.project import ProjectContext, load_template_vars_from_abt_yaml, load_template_vars_from_vars_yaml
    from abt.project_root import resolve_project_root
    from abt.runtime_context import safe_activate_project

    mf = Path(manifest_file).resolve()
    if not mf.is_file():
        raise AbtError(f"--manifest file not found: {mf}", code="E_MANIFEST_MISSING")
    manifest = load_manifest(mf)
    root = resolve_project_root(project_root)

    ctx = ProjectContext.from_root(root)
    providers_dir = ctx.providers_dir if ctx.providers_dir.is_dir() else None
    merged_template_vars = {
        **load_template_vars_from_vars_yaml(root),
        **load_template_vars_from_abt_yaml(root),
        **(cli_vars or {}),
    }

    pd = Path(profiles_dir).resolve() if profiles_dir else None
    safe_activate_project(
        root, profiles_dir=pd, target=target, publish_profile_env=True, project_config=manifest.project_config
    )

    return manifest, root, merged_template_vars, providers_dir


__all__ = ["load_manifest_file"]
