"""``abt lint [--fix]`` — normalize agent .md and standalone-resource .yaml formatting.

Parse-then-reprint using the same canonical serializers used across the
codebase so hand-edited and generated files always converge to identical bytes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from abt.infra.yaml.dump import dump_agent_md, dump_resource_yaml
from abt.infra.yaml.frontmatter import split_yaml_frontmatter
from abt.project import ProjectContext


def _canonical_agent_text(text: str) -> str | None:
    split = split_yaml_frontmatter(text)
    if not split.has_closing_delimiter or not split.yaml_ok:
        return None  # unparseable — skip silently
    return dump_agent_md(dict(split.data), split.remainder)


def _canonical_yaml_text(text: str) -> str | None:
    try:
        data: Any = yaml.safe_load(text)
    except yaml.YAMLError:
        return None  # unparseable — skip silently
    if not isinstance(data, dict):
        return None
    return dump_resource_yaml(data)


def _lint_agent_file(path: Path) -> str | None:
    """Return canonical content for *path*, or None if already canonical."""
    text = path.read_text(encoding="utf-8")
    canonical = _canonical_agent_text(text)
    return canonical if canonical is not None and canonical != text else None


def _lint_yaml_file(path: Path) -> str | None:
    """Return canonical content for *path*, or None if already canonical."""
    text = path.read_text(encoding="utf-8")
    canonical = _canonical_yaml_text(text)
    return canonical if canonical is not None and canonical != text else None


_YAML_RESOURCE_DIRS = frozenset({"sources", "exposures", "retrievers", "transformers", "triggers"})


def canonical_scaffold_text(rel: str | Path, text: str) -> str:
    """*text* in the form ``abt lint`` expects for the file at project-relative *rel*.

    ``abt init`` writes through this so a fresh scaffold never fails ``abt lint`` -- the
    templates are free-form strings and cannot be kept byte-identical to the serializer by hand.
    """
    rel = Path(rel)
    if len(rel.parts) != 2:
        return text
    directory, name = rel.parts
    if directory == "agents" and name.endswith(".md"):
        canonical = _canonical_agent_text(text)
    elif directory in _YAML_RESOURCE_DIRS and name.endswith(".yaml"):
        canonical = _canonical_yaml_text(text)
    else:
        return text
    return text if canonical is None else canonical


def lint_project(
    project_root: str | Path,
    *,
    fix: bool = False,
) -> list[str]:
    """Check (and optionally fix) formatting for all agent and standalone-resource files.

    Returns a list of relative paths that were (or would be) reformatted.
    """
    from abt.infra.io.atomic_write import atomic_write_text

    root = Path(project_root).resolve()
    ctx = ProjectContext.from_root(root)

    dirty: list[str] = []

    checks: list[tuple[Path, str, Any]] = [
        (ctx.agents_dir, "*.md", _lint_agent_file),
        (ctx.sources_dir, "*.yaml", _lint_yaml_file),
        (ctx.exposures_dir, "*.yaml", _lint_yaml_file),
        (ctx.retrievers_dir, "*.yaml", _lint_yaml_file),
        (ctx.transformers_dir, "*.yaml", _lint_yaml_file),
        (ctx.triggers_dir, "*.yaml", _lint_yaml_file),
    ]

    for directory, pattern, checker in checks:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(pattern)):
            canonical = checker(path)
            if canonical is None:
                continue
            rel = str(path.relative_to(root))
            dirty.append(rel)
            if fix:
                atomic_write_text(path, canonical)

    return dirty
