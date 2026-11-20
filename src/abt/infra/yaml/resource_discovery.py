"""Shared YAML-resource discovery for ``sources/`` and ``exposures/``.

Both resource families share the same on-disk shape:

- Lives under a single directory scanned recursively for ``*.y(a)ml`` files.
- Each file contains a top-level mapping with a required ``name`` field and
  must not duplicate a previously-seen name.

This helper centralizes the scan + parse + validation loop so
:func:`abt.sources.discover_sources` and :func:`abt.exposures.discover_exposures`
both focus on their domain-specific field extraction only.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import yaml

from abt.exceptions import ManifestError
from abt.infra.ignore import filter_discovered_paths

__all__ = ["discover_yaml_resources"]


T = TypeVar("T")


def discover_yaml_resources(
    resources_dir: Path,
    *,
    project_root: Path,
    resource_label: str,
    build: Callable[[str, dict, Path], T],
) -> dict[str, T]:
    """Scan ``resources_dir/**/*.y(a)ml`` and call *build* for each entry.

    Parameters
    ----------
    resources_dir:
        Directory to scan. Returns an empty dict when missing (treated as "no
        resources declared"), matching the existing ``discover_sources`` /
        ``discover_exposures`` behaviour.
    project_root:
        Used only for readable relative paths in error messages.
    resource_label:
        Human label (``"source"`` / ``"exposure"``) used in error messages.
    build:
        Callback receiving ``(name, raw_dict, file_path)`` and returning the
        domain resource. Raised exceptions propagate unchanged.
    """
    if not resources_dir.is_dir():
        return {}

    out: dict[str, T] = {}
    files = filter_discovered_paths(
        sorted(list(resources_dir.rglob("*.yaml")) + list(resources_dir.rglob("*.yml"))),
        project_root,
    )
    for path in files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if raw is None:
            raw = {}
        rel = path.relative_to(project_root)
        if not isinstance(raw, dict):
            raise ManifestError(
                f"Invalid {resource_label} YAML in {rel} (expected mapping)",
                code="E_INVALID_RESOURCE_YAML",
            )
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ManifestError(
                f"{resource_label.capitalize()} file {rel} is missing required 'name'",
                code="E_INVALID_RESOURCE_YAML",
            )
        if name in out:
            raise ManifestError(
                f"Duplicate {resource_label} name {name!r}: {rel} and earlier definition",
                code="E_DUPLICATE_RESOURCE",
            )
        out[name] = build(name, raw, path)
    return out
