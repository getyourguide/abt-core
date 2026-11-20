"""Resolve tools, skills, and few-shots from :class:`~abt.runtime.agent_node.AgentNode` (single choke layer)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage

from abt.log import get_logger
from abt.packages.discovery import resolve_package_root_by_python_id
from abt.packages.errors import InvalidPackageToolSpec, PackageWriteViolation
from abt.packages.expander import build_package_expander
from abt.packages.tool_specs import classify_tool_specs, package_shorthands_for_project
from abt.runtime.agent_node import AgentNode
from abt.runtime.few_shot_parser import parse_agent_few_shots
from abt.runtime.tool_registry import ManifestToolRegistry, ToolModuleLoadError, ToolRegistry
from abt.skills import normalize_skill_sources

logger = get_logger(__name__)

#: Pass as ``few_shot_bodies=`` to :meth:`ToolingResolver.resolve` to read few-shot files from disk via ``node.few_shots``.
FEW_SHOTS_LOAD_FROM_DISK: Any = object()


def _rewrite_skill_entry_for_packages(raw: str, package_root: Path) -> str:
    s = raw.strip()
    if s.startswith("/"):
        return s
    if "." not in s:
        return s
    first, rest = s.split(".", 1)
    if not rest.strip():
        return s
    pkg = resolve_package_root_by_python_id(package_root, first)
    if pkg is None:
        return s
    return f"/.packages/{pkg.name}/skills/{rest}"


@dataclass(frozen=True)
class AgentTooling:
    """Concrete tool/skill/few-shot payload merged from one :class:`AgentNode`."""

    tools: list[object]
    skills: list[str]
    skill_allowlist: dict[str, frozenset[str]] | None
    few_shots: list[BaseMessage]


def _default_mcp_registry() -> Any:
    from abt.runtime.project_runtime import get_mcp_registry

    return get_mcp_registry()


def _active_packages_config() -> dict[str, Any] | None:
    """Compiled ``config.packages`` of the active manifest (never re-read from ``abt.yaml``)."""
    from abt.runtime.effective_config import active_project_config

    pc = active_project_config()
    return pc.packages if pc is not None else None


class ToolingResolver:
    """Load Python + MCP tools, normalize skill sources, and materialize few-shot messages."""

    def __init__(
        self,
        *,
        tools_registry: dict[str, object],
        package_root: Path,
        few_shots_dir: Path,
        project_root: Path,
        get_mcp_registry: Callable[[], Any] | None = None,
    ) -> None:
        self._tools_registry = tools_registry
        self._package_root = package_root
        # ``.abt_packages/`` lives under the abt project root (the ``abt.yaml`` directory). The skills
        # ``package_root`` may resolve elsewhere (e.g. ``project.parent.parent`` when the project has no
        # ``.agents/``/``external/``), so package-tool discovery must not piggyback on it.
        self._project_root = project_root
        self._few_shots_dir = few_shots_dir
        self._get_mcp_registry = get_mcp_registry or _default_mcp_registry

    @staticmethod
    def resolve_skills(
        raw: list[str] | None,
        agent_name: str,
        *,
        package_root: Path,
        skill_run_results_dir: Path,
        skill_roots: list[Path] | None = None,
    ) -> tuple[list[str], dict[str, frozenset[str]] | None]:
        """Normalise an agent's ``skills:``; bare names resolve against *skill_roots* (``paths.skills``)."""
        if raw is None:
            return [], None
        if not isinstance(raw, list) or not all(isinstance(s, str) for s in raw):
            raise ValueError(f"'skills' for agent '{agent_name}' must be a list of strings")
        from abt.skills.paths import expand_skill_name
        from abt.skills.refs import RemoteSkillRef, parse_skill_entry, slug_from_ref

        virtual = []
        for s in raw:
            parsed = parse_skill_entry(s)
            if isinstance(parsed, RemoteSkillRef):
                slug = slug_from_ref(parsed)
                virtual.append(f"/.remote/{parsed.provider}/{slug}/")
            else:
                w = _rewrite_skill_entry_for_packages(parsed, package_root)
                w = expand_skill_name(
                    w, skill_roots=skill_roots or [], package_root=package_root, run_results_dir=skill_run_results_dir
                )
                virtual.append(w if w.startswith("/") else f"/{w}")
        return normalize_skill_sources(
            virtual,
            package_root=package_root,
            run_results_dir=skill_run_results_dir,
        )

    def _skill_roots(self) -> list[Path]:
        from abt.project import ProjectContext

        return ProjectContext.from_root(self._project_root).skills_dirs

    def load_few_shot_bodies_from_disk(self, node: AgentNode) -> list[str] | None:
        if not node.few_shots:
            return None
        out: list[str] = []
        root = self._few_shots_dir.resolve()
        for rel in node.few_shots:
            path = (self._few_shots_dir / rel).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                logger.warning(
                    "Agent '%s' few_shot path escapes few_shots_dir (%r) — skipping",
                    node.name,
                    rel,
                )
                continue
            if not path.is_file():
                logger.warning(
                    "Agent '%s' references missing few_shot file '%s' — skipping",
                    node.name,
                    rel,
                )
                continue
            out.append(path.read_text(encoding="utf-8").strip())
        return out or None

    async def aload_tools(
        self,
        specs: list[str] | None,
        *,
        agent_name: str,
        role: str = "agent",
        run_results_dir: Path,
    ) -> list[object]:
        del run_results_dir  # reserved for package/MCP loaders
        raw_specs = specs or []
        shorthands = package_shorthands_for_project(self._project_root)
        mcp_registry = self._get_mcp_registry()
        py_specs, package_specs, mcp_specs = classify_tool_specs(
            raw_specs,
            package_shorthands=shorthands,
        )
        expander = build_package_expander(self._project_root, _active_packages_config())
        registry_keys: list[str] = list(py_specs)
        if package_specs:
            expanded = expander.expand_specs(package_specs)
            if expanded.invalid_specs:
                raise InvalidPackageToolSpec(agent_name=agent_name, invalid_specs=expanded.invalid_specs)
            if expanded.blocked_write_specs:
                raise PackageWriteViolation(agent_name=agent_name, blocked_specs=expanded.blocked_write_specs)
            registry_keys.extend(expanded.registry_tools)
        if isinstance(self._tools_registry, ManifestToolRegistry) and self._tools_registry.uses_isolation(
            registry_keys
        ):
            from abt.packages.isolated_tools import require_uv

            require_uv()  # before any tool module loads: a missing uv is not a tool import failure
        out: list[object] = []
        seen_registry: set[str] = set()
        for t in registry_keys:
            if t in seen_registry:
                continue
            tool = self._tools_registry.get(t)
            if tool is None:
                registry = self._tools_registry
                failures = registry.failures_for(t) if isinstance(registry, ToolRegistry) else []
                if failures:
                    raise ToolModuleLoadError(agent_name=agent_name, tool_name=t, load_errors=failures)
                logger.warning(
                    "Unknown tool '%s' for %s '%s' — skipping%s",
                    t,
                    role,
                    agent_name,
                    # A tool added to tools/ after the last compile is not in the manifest the runtime loads from.
                    " (not in the compiled manifest; run `abt compile` if the tool was added since)"
                    if isinstance(registry, ManifestToolRegistry)
                    else "",
                )
                continue
            seen_registry.add(t)
            out.append(tool)
        if mcp_specs:
            out.extend(await mcp_registry.aload_tools(mcp_specs))
        return out

    async def resolve(
        self,
        node: AgentNode,
        *,
        agent_label: str,
        role: str = "agent",
        skill_run_results_dir: Path,
        run_results_dir: Path,
        few_shot_bodies: list[str] | Any | None = FEW_SHOTS_LOAD_FROM_DISK,
    ) -> AgentTooling:
        """Resolve all tooling for *node*.

        *few_shot_bodies* — ``FEW_SHOTS_LOAD_FROM_DISK`` (default): read bodies from disk using
        ``node.few_shots`` paths. A concrete ``list`` (including ``[]``): parse those YAML strings
        (e.g. preloaded from the manifest). Explicit ``None`` is treated like ``[]`` (no few-shot
        messages); prefer ``[]`` for clarity.
        """
        tools = await self.aload_tools(
            node.tools,
            agent_name=agent_label,
            role=role,
            run_results_dir=run_results_dir,
        )
        skills, allow = self.resolve_skills(
            node.skills,
            agent_label,
            package_root=self._package_root,
            skill_run_results_dir=skill_run_results_dir,
            skill_roots=self._skill_roots(),
        )
        if few_shot_bodies is FEW_SHOTS_LOAD_FROM_DISK:
            bodies = self.load_few_shot_bodies_from_disk(node)
        else:
            bodies = few_shot_bodies
        few_shots = parse_agent_few_shots(bodies)
        return AgentTooling(tools=tools, skills=skills, skill_allowlist=allow, few_shots=few_shots)


__all__ = ["FEW_SHOTS_LOAD_FROM_DISK", "AgentTooling", "ToolingResolver"]
