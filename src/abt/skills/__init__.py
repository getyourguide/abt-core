"""Skill path normalization, Deep Agents backend wrapper, and LangChain middleware."""

from __future__ import annotations

from abt.skills.backend import SkillFilteringCompositeBackend
from abt.skills.paths import (
    expand_skill_name,
    filter_skill_dir_paths_by_allowlist,
    normalize_skill_source_virtual,
    normalize_skill_sources,
    skill_name_matches,
    virtual_skill_path_to_disk,
)
from abt.skills.vanilla_middleware import AbtSkillsMiddleware

__all__ = [
    "AbtSkillsMiddleware",
    "SkillFilteringCompositeBackend",
    "expand_skill_name",
    "filter_skill_dir_paths_by_allowlist",
    "normalize_skill_source_virtual",
    "normalize_skill_sources",
    "skill_name_matches",
    "virtual_skill_path_to_disk",
]
