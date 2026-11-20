"""Parse ``abt_packages.yml`` at the project root."""

from __future__ import annotations

import functools
import importlib.metadata
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from abt.packages.errors import IncompatibleAbtCoreVersion

PackageKind = Literal["git", "local"]


@dataclass(frozen=True)
class PackageDeclaration:
    kind: PackageKind
    git_url: str | None = None
    revision: str | None = None
    local_path: str | None = None
    #: Optional sub-path within the cloned repo to use as the package root.
    #: Useful when the abt package lives inside a monorepo (e.g. ``packages/abt-git-tools``).
    subdirectory: str | None = None


_GIT_URL_SCHEMES = ("https://", "ssh://", "git://")
# ``user@host:path``, the scp-style form of an SSH remote.
_SCP_LIKE_URL = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9._-]*@[A-Za-z0-9.-]+:\S+")


def validate_git_url(url: str) -> None:
    """Raise unless *url* is an https, ssh or git remote.

    The URL becomes a ``git clone`` argument: a leading ``-`` is read as an option (``--upload-pack=CMD`` runs
    CMD), and ``file://``, plain paths and ``ext::`` transports reach local files or programs. Local sources
    belong under ``local:``.
    """
    if url.startswith(_GIT_URL_SCHEMES) and not any(c.isspace() or ord(c) < 32 for c in url):
        return
    if _SCP_LIKE_URL.fullmatch(url) and not any(ord(c) < 32 for c in url):
        return
    raise ValueError(
        f"Invalid git URL {url!r} in abt_packages.yml: expected https://, ssh://, git:// or user@host:path. "
        "Use `local:` for a directory on disk."
    )


def validate_git_revision(revision: str) -> None:
    """Raise if *revision* could be read by git as an option or is not a single token.

    It is passed to ``git fetch``, ``git checkout`` and ``git ls-remote``; ``--upload-pack=CMD`` would run CMD.
    """
    if revision.startswith("-") or any(c.isspace() or ord(c) < 32 for c in revision):
        raise ValueError(
            f"Invalid revision {revision!r} in abt_packages.yml: it must be a branch, tag or commit SHA, "
            "and must not start with '-' or contain whitespace."
        )


def load_abt_packages_spec(project_root: Path) -> list[PackageDeclaration]:
    path = project_root.resolve() / "abt_packages.yml"
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in abt_packages.yml: {exc}") from exc
    if not isinstance(data, dict):
        return []
    raw_list = data.get("packages")
    if not isinstance(raw_list, list):
        return []
    out: list[PackageDeclaration] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        if "git" in item:
            url = str(item["git"] or "").strip()
            rev = str(item.get("revision") or item.get("rev") or "main").strip() or "main"
            subdir_raw = item.get("subdirectory") or item.get("subdir") or ""
            subdir = str(subdir_raw).strip() or None
            if subdir is not None:
                # Reject absolute paths and traversal attempts upfront.
                if Path(subdir).is_absolute() or ".." in Path(subdir).parts:
                    raise ValueError(
                        f"Invalid subdirectory {subdir!r} in abt_packages.yml: "
                        "must be a relative, non-absolute path with no '..' components"
                    )
            if url:
                validate_git_url(url)
                validate_git_revision(rev)
                out.append(PackageDeclaration(kind="git", git_url=url, revision=rev, subdirectory=subdir))
        elif "local" in item:
            lp = str(item["local"] or "").strip()
            if lp:
                out.append(PackageDeclaration(kind="local", local_path=lp))
        else:
            raise ValueError(f"Unsupported entry in abt_packages.yml: {item!r}. Use a git: or local: source.")
    return out


def load_package_manifest(package_root: Path) -> dict[str, Any]:
    """Read ``abt_package.yaml`` inside an installed package (optional)."""
    for name in ("abt_package.yaml", "abt_package.yml"):
        p = package_root / name
        if p.is_file():
            try:
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError as exc:
                raise ValueError(f"Invalid YAML in package manifest {p}: {exc}") from exc
            return data if isinstance(data, dict) else {}
    return {}


def package_python_id(manifest_name: str) -> str:
    """Normalize ``name:`` from manifest for ``pkg.segment`` references (dashes → underscores)."""
    return str(manifest_name or "").strip().replace("-", "_")


@functools.lru_cache(maxsize=1)
def installed_abt_core_version() -> str:
    """Installed ``abt-core`` version, or ``"0.0.0"`` when metadata is unavailable (e.g. source checkout)."""
    try:
        return importlib.metadata.version("abt-core")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def check_requires_abt_core(spec_str: str | None, *, label: str, installed_version: str) -> None:
    """Raise on a ``requires-abt-core`` (PEP 440 specifier) problem — the single choke
    point for this check, shared by ``abt deps``, compile-time validation, and the
    ``abt doctor`` rule so the comparison logic and error text live in exactly one place.

    Raises ``IncompatibleAbtCoreVersion`` when *installed_version* doesn't satisfy
    *spec_str*, or plain ``ValueError`` when *spec_str* itself is malformed (a
    package-authoring error, not a version-skew error — kept as a distinct class).

    Mirrors dbt's ``require-dbt-version``: a blank/missing spec is always compatible
    (opt-in check). ``installed_version == "0.0.0"`` means abt-core's own version
    couldn't be determined — skip rather than false-positive.
    """
    spec_str = str(spec_str or "").strip()
    if not spec_str:
        return
    try:
        specifier = SpecifierSet(spec_str)
    except InvalidSpecifier as exc:
        raise ValueError(f"package {label!r} has invalid requires-abt-core {spec_str!r}: {exc}") from exc
    if installed_version == "0.0.0":
        return
    try:
        version = Version(installed_version)
    except InvalidVersion:
        return
    if specifier.contains(version, prereleases=True):
        return
    raise IncompatibleAbtCoreVersion(
        package_id=label,
        requires=spec_str,
        installed=installed_version,
        message=(
            f"package {label!r} requires abt-core {spec_str}, but installed abt-core is {installed_version}. "
            "Run `abt deps --upgrade` for a compatible package revision, or align the installed abt-core version."
        ),
    )


__all__ = [
    "PackageDeclaration",
    "check_requires_abt_core",
    "installed_abt_core_version",
    "load_abt_packages_spec",
    "load_package_manifest",
    "package_python_id",
    "validate_git_revision",
    "validate_git_url",
]
