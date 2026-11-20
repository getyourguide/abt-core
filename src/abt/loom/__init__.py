"""abt Loom: cross-project agent composition via manifest-as-contract."""

from __future__ import annotations

from abt.loom.resolver import resolve_loom
from abt.loom.schema import LoomConfig, ManifestSource, ProjectEntry

__all__ = [
    "LoomConfig",
    "ManifestSource",
    "ProjectEntry",
    "resolve_loom",
]
