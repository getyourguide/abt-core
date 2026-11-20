"""``abt_packages.lock.yml`` — pins resolved commit SHAs for git packages.

Mirrors dbt's ``package-lock.yml``: a hash of the source ``abt_packages.yml``
gates reuse, so re-running ``abt deps`` is a deterministic no-op (same commit
every time) until the spec changes or ``--upgrade`` is passed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

LOCK_FILENAME = "abt_packages.lock.yml"


@dataclass(frozen=True, slots=True)
class LockedPackage:
    git_url: str
    subdirectory: str | None
    resolved_sha: str
    #: Installed directory name under .abt_packages/ — lets a rerun skip the
    #: clone/copy entirely when this dir already holds resolved_sha.
    dest_name: str | None = None


@dataclass(frozen=True, slots=True)
class PackageLock:
    source_hash: str
    packages: tuple[LockedPackage, ...]

    def find(self, *, git_url: str, subdirectory: str | None) -> LockedPackage | None:
        for pkg in self.packages:
            if pkg.git_url == git_url and pkg.subdirectory == subdirectory:
                return pkg
        return None


def compute_source_hash(spec_text: str) -> str:
    return hashlib.sha256(spec_text.encode("utf-8")).hexdigest()


def load_package_lock(project_root: Path) -> PackageLock | None:
    """Read ``abt_packages.lock.yml``. Returns ``None`` if missing or malformed."""
    path = project_root.resolve() / LOCK_FILENAME
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    source_hash = str(data.get("source_hash") or "")
    raw_packages = data.get("packages")
    packages: list[LockedPackage] = []
    for item in raw_packages if isinstance(raw_packages, list) else []:
        if not isinstance(item, dict):
            continue
        git_url = str(item.get("git") or "").strip()
        resolved_sha = str(item.get("resolved_sha") or "").strip()
        if not git_url or not resolved_sha:
            continue
        subdir_raw = item.get("subdirectory")
        subdirectory = str(subdir_raw).strip() if subdir_raw else None
        dest_name_raw = item.get("dest_name")
        dest_name = str(dest_name_raw).strip() if dest_name_raw else None
        packages.append(
            LockedPackage(git_url=git_url, subdirectory=subdirectory, resolved_sha=resolved_sha, dest_name=dest_name)
        )
    return PackageLock(source_hash=source_hash, packages=tuple(packages))


def write_package_lock(project_root: Path, *, source_hash: str, packages: list[LockedPackage]) -> None:
    """Overwrite ``abt_packages.lock.yml`` with the current fully-resolved state."""
    path = project_root.resolve() / LOCK_FILENAME
    doc: dict[str, Any] = {
        "source_hash": source_hash,
        "packages": [
            {
                "git": pkg.git_url,
                "subdirectory": pkg.subdirectory,
                "resolved_sha": pkg.resolved_sha,
                "dest_name": pkg.dest_name,
            }
            for pkg in packages
        ],
    }
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


__all__ = [
    "LOCK_FILENAME",
    "LockedPackage",
    "PackageLock",
    "compute_source_hash",
    "load_package_lock",
    "write_package_lock",
]
