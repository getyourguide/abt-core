"""Post-compile agent name resolution by tag.

Shared by :mod:`abt.doctor.filters`.
"""

from __future__ import annotations

from abt.artifacts.models import WritableManifest


def agents_matching_tag(manifest: WritableManifest, tag: str) -> frozenset[str]:
    """Agents whose ``tags`` contain *tag* (case-sensitive). Raises if none match."""
    t = tag.strip()
    if not t:
        raise ValueError("--tag value must be non-empty")
    matched = {n for n, ar in manifest.agents.items() if t in (ar.tags or [])}
    if not matched:
        raise ValueError(f"No agents found with tag {t!r}. Use `abt list --tags` to browse.")
    return frozenset(matched)


__all__ = ["agents_matching_tag"]
