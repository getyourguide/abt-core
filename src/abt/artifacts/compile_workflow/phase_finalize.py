"""Attach skills, MCP metadata, manifest envelope; optional selective filter."""

from __future__ import annotations

import difflib
import importlib.metadata
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from abt.artifacts.compile_workflow.types import (
    ContextPhaseResult,
    DiscoveryPhaseResult,
    SelectivePhaseResult,
    TemplateVarsPhaseResult,
    WirePhaseResult,
)
from abt.artifacts.models import (
    CompiledProjectConfig,
    ManifestMetadata,
    McpResource,
    McpToolInfo,
    SkillResource,
    WritableManifest,
)
from abt.core.handlers.manifest_build import build_handlers_map, build_project_handlers_config
from abt.infra.config.settings import get_settings
from abt.infra.io.path_resolution import resolve_package_root
from abt.infra.yaml.frontmatter import parse_yaml_frontmatter_dict, strip_yaml_frontmatter
from abt.log import get_logger
from abt.runtime.base import discover_tools
from abt.runtime.tool_registry import ToolRegistry, build_tool_resources

logger = get_logger(__name__)

try:
    _abt_version = importlib.metadata.version("abt-core")
except importlib.metadata.PackageNotFoundError:
    _abt_version = "0.0.0"


def _parse_keywords(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(k).strip() for k in raw if str(k).strip()]
    return [k.strip() for k in str(raw).split(",") if k.strip()]


def _parse_allowed_tools(fm: dict) -> list[str]:
    raw = fm.get("allowed-tools", "")
    if isinstance(raw, list):
        return [t.strip() for t in raw if str(t).strip()]
    if isinstance(raw, str):
        return raw.split()
    return []


def _collect_skills(
    skills_dirs: list[Path],
    external_dir: Path,
    *,
    package_root: Path,
    remote_skills_dir: Path | None = None,
) -> list[SkillResource]:
    """Scan SKILL.md files from local (one or more ``paths.skills`` roots), external, and remote dirs."""
    skills: list[SkillResource] = []
    seen_paths: set[str] = set()

    for skills_dir in skills_dirs:
        if not skills_dir.exists():
            continue
        try:
            rel_root = skills_dir.resolve().relative_to(package_root.resolve())
            virt_root = rel_root.as_posix()
        except ValueError:
            logger.warning(
                "Configured skills path %s is outside the project (paths.skills in abt.yaml) — skipping",
                skills_dir,
            )
            continue
        if virt_root == ".":
            virt_root = ""
        for skill_dir in sorted(skills_dir.iterdir()):
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue
            raw = skill_md.read_text(encoding="utf-8")
            fm = parse_yaml_frontmatter_dict(raw)
            slug = skill_dir.name
            path = f"/{virt_root}/{slug}/" if virt_root else f"/{slug}/"
            if path in seen_paths:
                logger.warning("Duplicate skill path %s (from %s) — keeping first occurrence", path, skills_dir)
                continue
            seen_paths.add(path)
            skills.append(
                SkillResource(
                    name=fm.get("name", slug),
                    description=fm.get("description", ""),
                    keywords=_parse_keywords(fm.get("keywords")),
                    content=strip_yaml_frontmatter(raw),
                    path=path,
                    source="local",
                    allowed_tools=_parse_allowed_tools(fm),
                )
            )

    if external_dir.exists():
        for submodule_dir in sorted(external_dir.iterdir()):
            if not submodule_dir.is_dir():
                continue
            submodule_name = submodule_dir.name
            ext_skills_dir = submodule_dir / ".claude" / "skills"
            if not ext_skills_dir.exists():
                continue
            for skill_dir in sorted(ext_skills_dir.iterdir()):
                skill_md = skill_dir / "SKILL.md"
                if not skill_md.exists():
                    continue
                raw = skill_md.read_text(encoding="utf-8")
                fm = parse_yaml_frontmatter_dict(raw)
                slug = skill_dir.name
                skills.append(
                    SkillResource(
                        name=fm.get("name", slug),
                        description=fm.get("description", ""),
                        keywords=_parse_keywords(fm.get("keywords")),
                        content=strip_yaml_frontmatter(raw),
                        path=f"/external/{submodule_name}/.claude/skills/{slug}/",
                        source=submodule_name,
                        allowed_tools=_parse_allowed_tools(fm),
                    )
                )

    if remote_skills_dir and remote_skills_dir.exists():
        for provider_dir in sorted(remote_skills_dir.iterdir()):
            if not provider_dir.is_dir():
                continue
            provider_name = provider_dir.name
            for skill_dir in sorted(provider_dir.iterdir()):
                skill_md = skill_dir / "SKILL.md"
                if not skill_md.exists():
                    continue
                raw = skill_md.read_text(encoding="utf-8")
                fm = parse_yaml_frontmatter_dict(raw)
                slug = skill_dir.name
                skills.append(
                    SkillResource(
                        name=fm.get("name", slug),
                        description=fm.get("description", ""),
                        keywords=_parse_keywords(fm.get("keywords")),
                        content=strip_yaml_frontmatter(raw),
                        path=f"/.remote/{provider_name}/{slug}/",
                        source=provider_name,
                        allowed_tools=_parse_allowed_tools(fm),
                    )
                )

    return skills


def _collect_mcps(tools_by_source: dict[str, list[dict[str, str]]] | None = None) -> list[McpResource]:
    from abt.runtime.project_runtime import get_mcp_registry

    rows = get_mcp_registry().list_mcp_sources_for_docs()
    discovered = tools_by_source or {}
    return [
        McpResource(
            name=r["name"],
            transport=r["transport"],
            url=r["url"],
            tools=[
                McpToolInfo(
                    name=str(tool.get("name", "")).strip(),
                    description=str(tool.get("description", "")).strip(),
                )
                for tool in discovered.get(r["name"], [])
                if str(tool.get("name", "")).strip()
            ],
        )
        for r in rows
    ]


def run_finalize_phase(
    project_root: Path,
    discovery: DiscoveryPhaseResult,
    selective: SelectivePhaseResult,
    context_phase: ContextPhaseResult,
    wired: WirePhaseResult,
    template_vars: TemplateVarsPhaseResult,
    *,
    discovered_tools: dict[str, list[dict[str, str]]],
    live: bool = True,
) -> WritableManifest:
    """Build :class:`~abt.artifacts.models.WritableManifest` and apply ``-s`` filtering."""
    root = project_root.absolute()

    settings = get_settings()
    package_root = resolve_package_root(
        discovery.project_config.package_root or settings.package_root,
        root,
    )

    workspace = discovery.project_ctx.workspace
    remote_skills_dir = workspace / "target" / "skills"
    _resolve_and_materialize_remote_skills(
        wired.agent_resources,
        remote_skills_dir=remote_skills_dir,
        agents_in_scope=selective.agents_to_compile_fully if selective.selective_consumers is not None else None,
        live=live,
    )

    skills = _collect_skills(
        discovery.project_ctx.skills_dirs,
        discovery.project_ctx.external_dir,
        package_root=package_root,
        remote_skills_dir=remote_skills_dir,
    )
    _expand_skill_names(
        wired, skill_roots=discovery.project_ctx.skills_dirs, package_root=package_root, workspace=workspace
    )
    _warn_skill_tool_mismatches(wired, skills)
    selective_scope = selective.agents_to_compile_fully if selective.selective_consumers is not None else None
    _validate_local_skill_refs(
        wired,
        skills,
        package_root=package_root,
        workspace=workspace,
        skill_roots=discovery.project_ctx.skills_dirs,
        agents_in_scope=selective_scope,
    )

    # Imported here, not in discovery: ``bootstrap`` runs discovery early just to scope credentials, before the
    # profile and dry-run env are active, and importing user tool code there would run it too soon.
    tool_registry = discover_tools(discovery.project_ctx.tools_dir, project_root=root)
    _validate_tool_refs(
        wired,
        tool_registry,
        agents_in_scope=selective_scope,
    )

    default_model = ""
    try:
        from abt.exceptions import ProfileError
        from abt.runtime_context import get_profile

        default_model = (get_profile().model_id or "").strip()
    except (RuntimeError, ProfileError):
        # No active profile during compile-only flows (e.g. abt compile without a target).
        pass

    handlers_map = build_handlers_map(discovery.handler_registry, project_root=root)
    try:
        handlers_config = build_project_handlers_config(
            discovery.project_config.handlers,
            registry=discovery.handler_registry,
            var_callable=template_vars.var_callable,
        )
    except Exception as exc:
        from abt.exceptions import CompilationError, ManifestError

        if isinstance(exc, (CompilationError, ManifestError)):
            raise
        raise CompilationError(
            f"Handler config validation failed: {exc}",
            code="E_HANDLER_CONFIG",
        ) from exc

    # Prepend project-level agent defaults to each per-site chain so the manifest carries
    # the fully-merged view (runtime only iterates ``on_success`` / ``on_failure``).
    from abt.core.handlers.merge import merge_chain

    merged_agents: dict[str, Any] = {}
    for name, agent in wired.agent_resources.items():
        merged_agents[name] = agent.model_copy(
            update={
                "on_success": list(
                    merge_chain(
                        tuple(handlers_config.agent_defaults.on_success),
                        tuple(agent.on_success),
                        site_label=f"agent {name}",
                    )
                ),
                "on_failure": list(
                    merge_chain(
                        tuple(handlers_config.agent_defaults.on_failure),
                        tuple(agent.on_failure),
                        site_label=f"agent {name}",
                    )
                ),
            }
        )

    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version=_abt_version,
            generated_at=datetime.now(UTC).isoformat(),
            invocation_id=str(uuid.uuid4()),
            project_name=discovery.project_name,
            default_model=default_model,
        ),
        agents=merged_agents,
        parent_map=discovery.parent_map,
        child_map=discovery.child_map,
        skills=skills,
        mcps=_collect_mcps(tools_by_source=discovered_tools),
        contexts=context_phase.context_resources,
        test_suites=[],
        sources=template_vars.source_resources,
        exposures=wired.exposure_resources,
        prompts=wired.prompt_resources,
        retrievers=discovery.retriever_resources,
        transformers=discovery.transformer_resources,
        triggers=discovery.trigger_resources,
        workflows=discovery.workflow_resources,
        handlers=handlers_map,
        tools=build_tool_resources(tool_registry),
        tool_import_errors=tool_registry.import_failures(relative_to=root),
        project_config=CompiledProjectConfig.model_validate(
            {**discovery.project_config.model_dump(exclude={"handlers"}), "handlers": handlers_config}
        ),
    )
    logger.info(
        "[COMPILE] Manifest built (project=%s, invocation_id=%s)",
        discovery.project_name,
        manifest.metadata.invocation_id,
    )
    if selective.selective_consumers is not None:
        # A selector decides what gets COMPILED, never what appears in the artifact: manifest.json
        # is always the whole project, matching dbt (`get_full_manifest` / `build_manifest` take no
        # selection parameter, in every dbt version). Out-of-scope agents are present with
        # `compiled=False` and empty rendered prompts; `AgentResource.is_runnable` is what every
        # consumer checks before executing or shipping one.
        logger.info(
            "[COMPILE] Selective compile: %d of %d agents compiled fully",
            len(selective.agents_to_compile_fully),
            len(manifest.agents),
        )
    return manifest


def rehydrate_remote_skills_from_manifest(
    manifest: WritableManifest,
    workspace: Path,
    *,
    live: bool = True,
) -> None:
    """Re-fetch remote skills missing from ``<workspace>/target/skills/`` for a cached *manifest*.

    Symmetric with :func:`~abt.artifacts.context_workflow.materialize_context_from_manifest`:
    every cache-hit path (:func:`~abt.artifacts.compile.compile_manifest`,
    :func:`~abt.commands.compile.compile_enriched_manifest`'s stateless and
    local partial-parse branches) returns a manifest without running
    :func:`run_finalize_phase` -- the only place ``github(...)`` skill refs are
    normally fetched. Skips any skill directory already on disk regardless of
    the lazy-context flag, since the cached manifest already proves the skill
    refs are unchanged.
    """
    _resolve_and_materialize_remote_skills(
        manifest.agents,
        remote_skills_dir=workspace / "target" / "skills",
        live=live,
        always_skip_existing=True,
    )


def _resolve_and_materialize_remote_skills(
    agents: dict[str, Any],
    *,
    remote_skills_dir: Path,
    agents_in_scope: frozenset[str] | None = None,
    live: bool = True,
    always_skip_existing: bool = False,
) -> None:
    """Scan agent skills entries for remote refs, fetch, and materialize to disk.

    When *agents_in_scope* is set (selective compile), only skills referenced
    by those agents are fetched — avoids unnecessary network calls for agents
    outside the ``-s`` scope.

    Unless *live*, an unresolvable remote skill degrades to a warning instead of
    aborting: ``abt watch`` must keep serving healthy workflows when one agent's
    skill ref (or its credentials) goes bad, mirroring offline context handling.

    *always_skip_existing* forces the "already materialized" disk check regardless
    of the lazy-context flag. Used when rehydrating a partial-parse cache hit
    (:func:`~abt.artifacts.compile.compile_manifest`): the cached manifest's
    fingerprint already proves project sources are unchanged, so a skill directory
    present on disk needs no re-fetch even in eager (non-lazy) mode.
    """
    from abt.artifacts.context_workflow import effective_lazy_context
    from abt.skills.refs import RemoteSkillRef, parse_skill_entry, slug_from_ref

    refs: dict[str, RemoteSkillRef] = {}
    for name, agent in agents.items():
        if agents_in_scope is not None and name not in agents_in_scope:
            continue
        for entry in agent.skills:
            parsed = parse_skill_entry(entry)
            if isinstance(parsed, RemoteSkillRef):
                key = f"{parsed.provider}:{parsed.repo}/{parsed.path}@{parsed.ref or 'HEAD'}"
                refs[key] = parsed

    if not refs:
        return

    skip_existing = always_skip_existing or effective_lazy_context()
    errors: list[str] = []
    fetched = 0

    from abt.skills.remote_fetch import fetch_remote_skill_directory, materialize_remote_skill

    for ref in refs.values():
        slug = slug_from_ref(ref)
        target_path = remote_skills_dir / ref.provider / slug / "SKILL.md"
        if skip_existing and target_path.is_file():
            logger.debug("Skip remote skill %s/%s (already materialized)", ref.provider, slug)
            continue

        try:
            files = fetch_remote_skill_directory(ref)
            materialize_remote_skill(ref, files, target_dir=remote_skills_dir)
            fetched += 1
        except Exception as exc:
            notes = getattr(exc, "__notes__", None) or []
            detail = "; ".join([str(exc), *notes])
            errors.append(f"{ref.provider}:{ref.repo}/{ref.path} — {detail}")
            logger.warning("Failed to fetch remote skill %s/%s: %s", ref.repo, ref.path, detail)

    if errors:
        noun = "remote skill" if len(errors) == 1 else "remote skills"
        detail = "\n".join(f"  - {e}" for e in errors)
        if not live:
            from abt.contracts.events import CompileStep, emit

            # Console shows this through the CLI reporter; the timestamped logger line goes to the log file only.
            emit(
                CompileStep(
                    message=f"⚠ {len(errors)} {noun} failed to resolve (agents keep their other skills):\n{detail}"
                )
            )
            logger.warning(
                "[COMPILE] %d %s failed to resolve — degrading (agents keep their other skills):\n%s",
                len(errors),
                noun,
                detail,
            )
        else:
            from abt.exceptions import CompilationError

            raise CompilationError(f"Failed to resolve {len(errors)} {noun}:\n{detail}")
    elif fetched:
        logger.info("[COMPILE] Resolved %d remote skill(s)", fetched)


def _expand_skill_names(
    wired: WirePhaseResult, *, skill_roots: list[Path], package_root: Path, workspace: Path
) -> None:
    """Rewrite bare skill names to their ``paths.skills`` path, so the manifest, docs and checks see paths."""
    from abt.skills.paths import expand_skill_name

    for name, agent in wired.agent_resources.items():
        expanded = [
            expand_skill_name(e, skill_roots=skill_roots, package_root=package_root, run_results_dir=workspace)
            for e in agent.skills
        ]
        if expanded != agent.skills:
            wired.agent_resources[name] = agent.model_copy(update={"skills": expanded})


def _validate_local_skill_refs(
    wired: WirePhaseResult,
    skills: list[SkillResource],
    *,
    package_root: Path,
    workspace: Path,
    skill_roots: list[Path] | None = None,
    agents_in_scope: frozenset[str] | None = None,
) -> None:
    """Crash compilation when a local ``skills:`` entry can't be resolved to a skill directory.

    Runtime (:func:`abt.runtime.agent_factory._vanilla_skill_roots`) silently drops any entry
    that doesn't resolve — an agent then loads with fewer skills than its frontmatter declares
    and nothing ever reports why. Catch it here instead, with a hint toward the likely intended
    path, mirroring the "Did you mean" pattern in :func:`abt.artifacts.agent_wire._closest_match`.
    A local name is a project misconfiguration in every compile mode, unlike a remote fetch that can fail transiently.
    """
    from abt.skills.paths import skill_name_matches, virtual_skill_path_to_disk
    from abt.skills.refs import RemoteSkillRef, parse_skill_entry

    known_slugs = {s.path.rstrip("/").rsplit("/", 1)[-1]: s.path.rstrip("/") for s in skills}

    errors: list[str] = []
    for agent_name, agent in wired.agent_resources.items():
        if agents_in_scope is not None and agent_name not in agents_in_scope:
            continue
        for entry in agent.skills:
            if isinstance(parse_skill_entry(entry), RemoteSkillRef):
                continue
            virt = entry if entry.startswith("/") else f"/{entry}"
            disk = virtual_skill_path_to_disk(virt, package_root=package_root, run_results_dir=workspace)
            if disk is not None and disk.is_dir():
                continue
            bare = entry.strip().strip("/")
            ambiguous = (
                []
                if "/" in bare
                else skill_name_matches(bare, skill_roots=skill_roots or [], package_root=package_root)
            )
            if len(ambiguous) > 1:
                errors.append(
                    f"Agent '{agent_name}' skills: {entry!r} matches more than one paths.skills root "
                    f"({', '.join(ambiguous)}) — use the full path."
                )
                continue
            match = difflib.get_close_matches(entry.rstrip("/").rsplit("/", 1)[-1], known_slugs, n=1)
            hint = f" Did you mean {known_slugs[match[0]]!r}?" if match else ""
            errors.append(f"Agent '{agent_name}' skills: {entry!r} not found.{hint}")

    if not errors:
        return
    noun = "skill" if len(errors) == 1 else "skills"
    detail = "\n".join(f"  - {e}" for e in errors)
    from abt.exceptions import CompilationError

    raise CompilationError(f"Failed to resolve {len(errors)} {noun}:\n{detail}", code="E_UNKNOWN_SKILL_REF")


def _validate_tool_refs(
    wired: WirePhaseResult,
    registry: ToolRegistry,
    *,
    agents_in_scope: frozenset[str] | None = None,
) -> None:
    """Crash compilation when an agent lists a Python tool that no tool module defines.

    At runtime an unknown tool is dropped with a log line and the agent runs without it — a model
    handed no tool can still claim it called one. Package specs (``git__git_log``) and MCP specs are
    validated by their own phases; this covers bare names. A name a failed module declares reports
    that module's import error rather than a bare "not found".
    """
    errors: list[str] = []
    for agent_name, agent in wired.agent_resources.items():
        if agents_in_scope is not None and agent_name not in agents_in_scope:
            continue
        if agent.loom_remote is not None:
            continue  # runs on its producer, against the producer's tools
        for spec in agent.tools or []:
            if not isinstance(spec, str) or "__" in spec or spec in registry:
                continue
            failures = registry.failures_for(spec)
            if failures:
                detail = "\n    ".join(failures)
                errors.append(
                    f"Agent '{agent_name}' tools: {spec!r} is not loaded: a tool module failed to import.\n    {detail}"
                )
                continue
            match = difflib.get_close_matches(spec, list(registry), n=1)
            hint = f" Did you mean {match[0]!r}?" if match else ""
            errors.append(f"Agent '{agent_name}' tools: {spec!r} not found.{hint}")

    if not errors:
        return
    noun = "tool" if len(errors) == 1 else "tools"
    detail = "\n".join(f"  - {e}" for e in errors)
    from abt.exceptions import CompilationError

    raise CompilationError(f"Failed to resolve {len(errors)} {noun}:\n{detail}", code="E_UNKNOWN_TOOL_REF")


def _tool_covered(agent_fmt: str, agent_tools: set[str]) -> bool:
    """Return True if ``agent_fmt`` (``source__tool_name``) is covered by ``agent_tools``."""
    if agent_fmt in agent_tools:
        return True
    source, _, _ = agent_fmt.partition("__")
    return f"{source}__*" in agent_tools


def _warn_skill_tool_mismatches(wired: WirePhaseResult, skills: list[SkillResource]) -> None:
    """Warn when a skill's allowed-tools requires a tool not declared on the using agent."""
    from abt.skills.refs import RemoteSkillRef, parse_skill_entry, slug_from_ref

    skill_by_path: dict[str, SkillResource] = {s.path.rstrip("/"): s for s in skills}

    for agent_name, agent in wired.agent_resources.items():
        if not agent.tools:
            continue  # no tool restriction — nothing to check

        agent_tool_set = set(agent.tools)

        for skill_entry in agent.skills:
            parsed = parse_skill_entry(skill_entry)
            if isinstance(parsed, RemoteSkillRef):
                slug = slug_from_ref(parsed)
                virtual = f"/.remote/{parsed.provider}/{slug}"
            else:
                virtual = skill_entry.rstrip("/")

            skill = skill_by_path.get(virtual)
            if skill is None or not skill.allowed_tools:
                continue

            for tool_spec in skill.allowed_tools:
                if not tool_spec.startswith("mcp__"):
                    continue
                agent_fmt = tool_spec[len("mcp__") :]
                if not _tool_covered(agent_fmt, agent_tool_set):
                    logger.warning(
                        "[COMPILE] Agent '%s' uses skill '%s' which requires tool '%s' not declared in agent tools",
                        agent_name,
                        skill.name,
                        tool_spec,
                    )
