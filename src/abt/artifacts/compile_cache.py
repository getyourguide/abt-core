"""Shared compile cache for stateless runs (outside project ``target/``)."""

from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import TYPE_CHECKING

from abt.artifacts.models import WritableManifest
from abt.artifacts.partial_parse import (
    read_cached_manifest,
    write_cached_manifest,
)
from abt.infra.io.private_dir import per_user_private_dir

if TYPE_CHECKING:
    from abt.project import ProjectContext


def compile_cache_root() -> Path:
    """Root directory for fingerprint-keyed compile caches."""
    raw = os.environ.get("ABT_COMPILE_CACHE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return _default_compile_cache_root()


@functools.cache
def _default_compile_cache_root() -> Path:
    """A per-user directory directly under the system temp dir, created ``0700``.

    Cached manifests are loaded and run, so a predictable path on a shared ``/tmp`` that another user pre-created
    (or planted a manifest in) must never be trusted. When the directory is not ours alone a fresh private one is
    used instead, and fixed for the process so a write and the read that follows see the same cache.
    """
    return per_user_private_dir("abt-compile-cache")


def cache_workspace_for_fingerprint(fingerprint: str) -> Path:
    """Workspace path whose ``target/`` holds the cache entry for *fingerprint*."""
    fp = fingerprint.strip()
    if not fp:
        msg = "compile cache fingerprint must be non-empty"
        raise ValueError(msg)
    return compile_cache_root() / fp[:2] / fp


def read_stateless_cached_manifest(
    *,
    project_root: Path,
    expected_fingerprint: str,
    context_key: str,
    project_ctx: ProjectContext | None = None,
) -> WritableManifest | None:
    """Load a cached manifest from the shared compile cache, or ``None`` on miss."""
    return read_cached_manifest(
        cache_workspace_for_fingerprint(expected_fingerprint),
        project_root,
        context_key=context_key,
        project_ctx=project_ctx,
    )


def write_stateless_cached_manifest(
    *,
    project_root: Path,
    fingerprint: str,
    context_key: str,
    manifest: WritableManifest,
    project_ctx: ProjectContext | None = None,
) -> None:
    """Persist *manifest* under the shared compile cache for *fingerprint*."""
    write_cached_manifest(
        cache_workspace_for_fingerprint(fingerprint),
        project_root,
        context_key=context_key,
        manifest=manifest,
        project_ctx=project_ctx,
    )


__all__ = [
    "cache_workspace_for_fingerprint",
    "compile_cache_root",
    "read_stateless_cached_manifest",
    "write_stateless_cached_manifest",
]
