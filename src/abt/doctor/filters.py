"""Post-compile agent filtering for ``abt doctor`` (``--tag``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from abt.manifest_agent_filters import agents_matching_tag

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


def resolve_doctor_agent_names(
    manifest: WritableManifest,
    *,
    filter_tag: str | None,
) -> frozenset[str] | None:
    """Return agent names to check, or ``None`` if no filter (check all manifest agents)."""
    if not filter_tag:
        return None
    return agents_matching_tag(manifest, filter_tag)


__all__ = ["resolve_doctor_agent_names"]
