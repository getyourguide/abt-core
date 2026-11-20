"""Shared per-package HTTP request timeout configuration."""

from __future__ import annotations

import os

from abt.packages.config import PackageProjectConfig

_DEFAULT_SECONDS = 30.0


def _env_timeout_seconds(env_prefix: str) -> float | None:
    for key in (f"{env_prefix}_REQUEST_TIMEOUT", f"ABT_{env_prefix}_REQUEST_TIMEOUT"):
        raw = os.environ.get(key, "").strip()
        if not raw:
            continue
        try:
            return max(0.1, float(raw))
        except ValueError:
            continue
    return None


def package_request_timeout_seconds(
    *,
    env_prefix: str,
    pkg_cfg: PackageProjectConfig | None = None,
    default: float = _DEFAULT_SECONDS,
) -> float:
    """Resolve timeout: ``config.packages.*.limits`` → env → default (30s)."""
    if pkg_cfg is not None:
        return pkg_cfg.limits.request_timeout_seconds
    env_val = _env_timeout_seconds(env_prefix.upper())
    if env_val is not None:
        return env_val
    return default


__all__ = ["package_request_timeout_seconds"]
