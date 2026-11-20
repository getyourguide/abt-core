"""Prompt discovery, schema merge, and template resolution for manifests."""

from __future__ import annotations

from pathlib import Path

import yaml

from abt.artifacts.models import PromptResource, PromptSchemaEntry, WritableManifest
from abt.context import VarCallable, render_prompt_override
from abt.exceptions import ManifestError
from abt.infra.ignore import filter_discovered_paths
from abt.infra.yaml.frontmatter import split_yaml_frontmatter, strip_html_comments
from abt.infra.yaml.yaml_helpers import normalize_non_empty_str_list as _normalize_tag_list
from abt.log import get_logger

logger = get_logger(__name__)


def _discover_prompt_schemas(prompts_dir: Path, project_root: Path) -> dict[str, PromptSchemaEntry]:
    entries: dict[str, PromptSchemaEntry] = {}
    files = filter_discovered_paths(
        sorted(list(prompts_dir.rglob("*.yml")) + list(prompts_dir.rglob("*.yaml"))),
        project_root,
    )
    for path in files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid prompt schema YAML in {path.relative_to(project_root)} (expected mapping)")
        rows = raw.get("prompts", [])
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise ValueError(
                f"Prompt schema file {path.relative_to(project_root)} has invalid 'prompts' (expected list)"
            )
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(
                    f"Prompt schema file {path.relative_to(project_root)} has invalid prompt entry (expected mapping)"
                )
            name = str(row.get("name", "")).strip()
            if not name:
                raise ValueError(
                    f"Prompt schema file {path.relative_to(project_root)} has prompt entry missing required 'name'"
                )
            tags = _normalize_tag_list(row.get("tags"), field_name=f"prompt '{name}' tags")
            description = str(row.get("description", "") or "")
            prev = entries.get(name)
            if prev is None:
                entries[name] = PromptSchemaEntry(name=name, description=description, tags=tags)
                continue
            merged_tags = sorted(set(prev.tags) | set(tags))
            merged_description = description if description.strip() else prev.description
            entries[name] = PromptSchemaEntry(
                name=name,
                description=merged_description,
                tags=merged_tags,
            )
    return entries


def discover_prompt_markdown_files(
    prompts_dir: Path,
    *,
    project_name: str,
    project_root: Path,
) -> dict[str, PromptResource]:
    """Load ``prompts/**/*.md`` into :class:`~abt.artifacts.models.PromptResource` rows.

     Keys default to the file's stem — its directory is irrelevant, same as ``agents/`` —
     so nesting prompts into subdirectories for organization never changes their workflow
     name. A file may still declare an explicit ``name:`` in a leading YAML frontmatter
     block to override the stem, same pattern as ``agents/``/``sources/``/``exposures/``
    .
    """
    if not prompts_dir.is_dir():
        return {}
    schemas = _discover_prompt_schemas(prompts_dir, project_root)
    out: dict[str, PromptResource] = {}
    for md_path in filter_discovered_paths(sorted(prompts_dir.rglob("*.md")), project_root):
        stem_name = md_path.stem
        if not stem_name.strip():
            continue
        try:
            raw_text = md_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Could not read prompt file {md_path.relative_to(project_root)}: {exc}") from exc
        split = split_yaml_frontmatter(raw_text)
        content = raw_text
        name = stem_name
        if split.has_closing_delimiter and split.yaml_ok:
            content = split.remainder
            explicit_name = split.data.get("name")
            has_name = not (explicit_name is None or (isinstance(explicit_name, str) and not explicit_name.strip()))
            if has_name:
                name = str(explicit_name).strip()
        content = strip_html_comments(content)
        if name in out:
            raise ManifestError(
                f"Duplicate prompt name {name!r}: {md_path.relative_to(project_root)} "
                f"(already defined in {out[name].source_path})",
                code="E_DUPLICATE_RESOURCE",
            )
        sch = schemas.get(name)
        description = sch.description if sch is not None else ""
        tags = list(sch.tags) if sch is not None else []
        uid = f"prompt.{project_name}.{name.replace('/', '.')}"
        out[name] = PromptResource(
            unique_id=uid,
            name=name,
            source_path=md_path.relative_to(project_root).as_posix(),
            content=content,
            description=description,
            tags=tags,
        )
    return out


def expand_prompt_entry_to_text(
    entry: str,
    prompts: dict[str, PromptResource] | None,
) -> str:
    """If *entry* names a discovered prompt (by name), return compiled/body text; else *entry*.

    Prompt references are name-only (no path separators). Nested prompt files are
    still discoverable, but callers should reference only a unique basename.
    """
    if not prompts:
        return entry
    key = (entry or "").strip()
    if not key:
        return entry
    if "/" in key:
        return entry
    matches = [k for k in prompts if k == key or k.endswith(f"/{key}")]
    if len(matches) == 1:
        pr = prompts[matches[0]]
        body = (pr.compiled_content or pr.content or "").strip()
        return body if body else entry
    return entry


def _render_literal_override(raw: str, var_callable: VarCallable | None) -> str:
    if var_callable is None:
        return raw
    return render_prompt_override(raw, var_callable=var_callable)


def resolve_user_prompt_argument(
    raw: str,
    manifest: WritableManifest,
    *,
    var_callable: VarCallable | None = None,
) -> str:
    """Resolve named prompt from precompiled manifest content; else render *raw* as a literal override.

    A resolved prompt's own ``{{ upstream(...) }}``/``{{ source(...) }}`` calls are left as
    literal text here — they resolve only once a real predecessor workflow node has run (see
    :func:`abt.core.compose.render_upstream_refs`), which this standalone resolution step has
    no access to.

    A *raw* that doesn't name a discovered prompt is a literal ``-p`` override —
    rendered through :func:`~abt.context.render_prompt_override` (when *var_callable*
    is given) so ``{{ var(...) }}`` in it resolves instead of reaching the model
    as raw Jinja text. Omit *var_callable* to return it untouched.
    """
    key = raw.strip()
    if not key:
        return raw
    if "/" in key:
        return _render_literal_override(raw, var_callable)
    prompts = getattr(manifest, "prompts", None)
    pr = None
    if isinstance(prompts, dict):
        matches = [k for k in prompts if k == key or k.endswith(f"/{key}")]
        if len(matches) == 1:
            pr = prompts[matches[0]]
    if pr is None:
        return _render_literal_override(raw, var_callable)
    return pr.compiled_content or pr.content
