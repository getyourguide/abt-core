"""Skills disclosure for vanilla LangChain ``create_agent`` agents (no Deep Agents backend)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest
from langchain_core.messages import SystemMessage
from langchain_core.tools import tool

from abt.infra.yaml.frontmatter import parse_yaml_frontmatter_dict, strip_yaml_frontmatter


def _scan_skill_descriptions(
    skill_roots: list[Path], allowed_skill_dirs: dict[Path, frozenset[str]] | None = None
) -> tuple[str, dict[str, Path]]:
    """Return (markdown summary, map skill_slug -> path to SKILL.md).

    A root in *allowed_skill_dirs* only contributes the child dirs named there.
    """
    lines: list[str] = []
    slug_to_md: dict[str, Path] = {}
    for root in skill_roots:
        if not root.is_dir():
            continue
        allowed = (allowed_skill_dirs or {}).get(root)
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or (allowed is not None and child.name not in allowed):
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            dir_name = child.name
            raw = skill_md.read_text(encoding="utf-8")
            fm = parse_yaml_frontmatter_dict(raw)
            title = fm.get("name", dir_name)
            slug = str(title)
            desc = (fm.get("description") or "").strip()
            existing = slug_to_md.get(slug)
            if existing is not None:
                if existing != skill_md:
                    raise ValueError(
                        f"Duplicate skill slug {slug!r} for SKILL.md files at "
                        f"{existing} and {skill_md}. Skill slugs must be unique across all skill_roots."
                    )
                continue
            slug_to_md[slug] = skill_md
            if dir_name != slug:
                existing_alias = slug_to_md.get(dir_name)
                if existing_alias is None or existing_alias == skill_md:
                    slug_to_md[dir_name] = skill_md
            lines.append(f"- **{title}** (`{slug}`): {desc}" if desc else f"- **{title}** (`{slug}`)")
    if not lines:
        return "", slug_to_md
    body = "## Available skills\n\n" + "\n".join(lines)
    body += (
        "\n\nUse the `read_skill` tool with the skill directory name (slug) to load the full SKILL.md body."
        " Use `read_skill_file` to read supporting files (e.g. references, configs) from the skill directory."
    )
    return body, slug_to_md


def _make_read_skill_tool(slug_to_md: dict[str, Path]):
    @tool
    def read_skill(skill_slug: str) -> str:
        """Load the full SKILL.md body for a skill. Pass the skill directory name (slug)."""
        p = slug_to_md.get(skill_slug.strip())
        if p is None:
            return f"Unknown skill slug {skill_slug!r}. Known: {', '.join(sorted(slug_to_md)) or '(none)'}"
        return strip_yaml_frontmatter(p.read_text(encoding="utf-8"))

    return read_skill


#: Cap on the file listing a not-found error carries, so a large skill can't flood the context.
_MAX_LISTED_SKILL_FILES = 50


def _skill_file_listing(skill_dir: Path) -> str:
    """Relative paths of the files a skill actually ships, for a not-found error."""
    try:
        paths = sorted(
            str(f.relative_to(skill_dir))
            for f in skill_dir.rglob("*")
            if f.is_file() and not any(part.startswith(".") for part in f.relative_to(skill_dir).parts)
        )
    except OSError:
        return ""
    if not paths:
        return ""
    shown = paths[:_MAX_LISTED_SKILL_FILES]
    more = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
    return f" Files in this skill: {', '.join(shown)}.{more}"


def _make_read_skill_file_tool(slug_to_md: dict[str, Path]):
    @tool
    def read_skill_file(skill_slug: str, relative_path: str) -> str:
        """Read a supporting file from a skill directory (e.g. references, configs).

        Args:
            skill_slug: Skill directory name (slug).
            relative_path: Path relative to the skill directory. A skill does not have to
                ship any supporting file -- a miss lists what it does ship.
        """
        p = slug_to_md.get(skill_slug.strip())
        if p is None:
            return f"Unknown skill slug {skill_slug!r}. Known: {', '.join(sorted(slug_to_md)) or '(none)'}"
        skill_dir = p.parent.resolve()
        target = (skill_dir / relative_path).resolve()
        if not target.is_relative_to(skill_dir):
            return f"Path escapes skill directory: {relative_path!r}"
        if not target.is_file():
            return f"File not found: {relative_path!r} in skill {skill_slug!r}.{_skill_file_listing(skill_dir)}"
        return target.read_text(encoding="utf-8")

    return read_skill_file


@dataclass
class AbtSkillsMiddleware(AgentMiddleware):
    """Inject skill summaries into the system prompt and register ``read_skill``.

    Tools are exposed via the ``tools`` attribute so ``lc_create_agent`` registers
    them in the ToolNode at agent creation time.  The system prompt is augmented
    lazily on first model call (after scanning skill roots).
    """

    skill_roots: list[Path] = field(default_factory=list)
    #: Root -> child skill dirs it may contribute; roots not listed contribute all of theirs.
    allowed_skill_dirs: dict[Path, frozenset[str]] = field(default_factory=dict)
    _slug_map: dict[str, Path] = field(default_factory=dict, repr=False)
    _summary_block: str = field(default="", repr=False)
    _cached_skill_roots: tuple[Path, ...] = field(default_factory=tuple, repr=False)

    def __post_init__(self) -> None:
        self._do_scan()

    def _do_scan(self) -> None:
        current_roots = tuple(self.skill_roots)
        block, slug_map = _scan_skill_descriptions(self.skill_roots, self.allowed_skill_dirs)
        self._slug_map.clear()
        self._slug_map.update(slug_map)
        self._summary_block = block
        self._cached_skill_roots = current_roots

    @property
    def tools(self) -> list:
        """Tools registered in the ToolNode by langchain's create_agent."""
        if not self._slug_map:
            return []
        return [_make_read_skill_tool(self._slug_map), _make_read_skill_file_tool(self._slug_map)]

    async def awrap_model_call(self, request: ModelRequest, handler):
        current_roots = tuple(self.skill_roots)
        if current_roots != self._cached_skill_roots:
            self._do_scan()

        block = self._summary_block
        if not block and not self._slug_map:
            return await handler(request)

        sm = request.system_message
        if sm is None:
            base = ""
        elif isinstance(sm.content, str):
            base = sm.content
        else:
            base = str(sm.content)
        if block:
            combined = f"{base}\n\n{block}" if base.strip() else block
        else:
            combined = base

        new_req = request.override(
            system_message=SystemMessage(content=combined),
        )
        return await handler(new_req)

    def wrap_model_call(self, request: ModelRequest, handler):
        raise NotImplementedError("Use async agent execution (astream/ainvoke).")
