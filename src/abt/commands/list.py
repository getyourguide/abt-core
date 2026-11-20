"""List agents (shared CLI + SDK)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.artifacts import compile_manifest, enrich_manifest_for_docs
from abt.profiles.models import ProfileTarget
from abt.project import ProjectContext
from abt.project_root import require_project_root
from abt.selector import resolve_list_selector

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


@dataclass(frozen=True, slots=True)
class AgentWiringView:
    """Resolved agent wiring for ``abt list --agent`` (retrievers).

    No ``sources``/``exposures``/``prompts`` field: all three are workflow nodes now, not
    part of an agent's own wiring.
    """

    stem: str
    name: str
    agent: str
    retrievers: tuple[str, ...]
    #: Agents that list this one under ``subagents:`` (i.e. "who may call me").
    downstream_consumers: tuple[str, ...] = ()


def compile_for_listing(
    project_root: str | Path,
    *,
    target: str | None,
    profiles_dir: Path | None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None,
    publish_profile_env: bool = True,
    required_namespaces: frozenset[str] | None = None,
) -> tuple[Path, WritableManifest]:
    """Offline compile + docs enrichment, for listings (``abt list``, ``abt run``/``dispatch`` with no target)."""
    root = require_project_root(str(project_root))
    os.environ["ABT_PROJECT_ROOT"] = str(root)
    ctx = ProjectContext.from_root(root)
    ctx.apply_env()

    from abt.runtime_context import safe_activate_project

    safe_activate_project(
        root,
        profiles_dir=profiles_dir,
        target=target,
        publish_profile_env=publish_profile_env,
        profile=profile,
        required_namespaces=required_namespaces,
    )

    manifest = compile_manifest(root, cli_vars=cli_vars, live=False)
    enriched = enrich_manifest_for_docs(manifest, root)
    return root, enriched


def resolve_tag_entrypoints(manifest: WritableManifest, tag: str) -> list[str]:
    """Entrypoint workflow names (``trigger:`` set) carrying *tag*, sorted (``abt dispatch -s tag:<t>``).

    Each is dispatched as its own independent run; tags are the only grouping mechanism.
    Raises ``ValueError`` naming the known entrypoint tags when *tag* matches nothing.
    """
    if not tag:
        raise ValueError("tag: selector requires a non-empty tag after 'tag:'")
    entrypoints = {name: wf for name, wf in manifest.workflows.items() if wf.trigger is not None}
    matches = sorted(name for name, wf in entrypoints.items() if tag in wf.tags)
    if not matches:
        known = sorted({t for wf in entrypoints.values() for t in wf.tags})
        raise ValueError(f"No entrypoint workflows with tag {tag!r}. Known entrypoint tags: {known or '(none)'}")
    return matches


def _listing_required_namespaces(list_selector: str | None) -> frozenset[str] | None:
    """Without ``-s`` a listing selects no agent, so no credential namespace is required (as in a whole-project
    compile): an unset ``env_var()`` for a provider no agent uses must not fail ``abt list``."""
    return None if (list_selector or "").strip() else frozenset()


def _load_list_manifest(
    project_root: str | Path,
    *,
    target: str | None,
    profiles_dir: Path | None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None,
    publish_profile_env: bool = True,
    list_selector: str | None = None,
):
    root, enriched = compile_for_listing(
        project_root,
        target=target,
        profiles_dir=profiles_dir,
        profile=profile,
        cli_vars=cli_vars,
        publish_profile_env=publish_profile_env,
        required_namespaces=_listing_required_namespaces(list_selector),
    )
    allowed: frozenset[str] | None = None
    if list_selector and list_selector.strip():
        allowed = resolve_list_selector(enriched, list_selector.strip())
    return root, enriched, allowed


def list_agent_wiring(
    project_root: str | Path,
    *,
    filter_agent: str,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None = None,
    publish_profile_env: bool = True,
    list_selector: str | None = None,
) -> AgentWiringView:
    """Return agent wiring (prompts, retrievers, exposures) for ``--agent`` / SDK."""
    stem = filter_agent.strip()
    if not stem:
        raise ValueError("--agent value must be non-empty")

    _root, enriched = compile_for_listing(
        project_root,
        target=target,
        profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
        profile=profile,
        cli_vars=cli_vars,
        publish_profile_env=publish_profile_env,
        required_namespaces=_listing_required_namespaces(list_selector),
    )

    agent = enriched.agents.get(stem)
    if agent is None:
        known = ", ".join(sorted(enriched.agents)[:20]) if enriched.agents else "(none)"
        raise ValueError(f"Unknown agent {stem!r}. Known agents include: {known}")

    if list_selector and list_selector.strip():
        allowed = resolve_list_selector(enriched, list_selector.strip())
        if stem not in allowed:
            raise ValueError("No agents match the combined -s/--select and --agent filters.")

    return AgentWiringView(
        stem=stem,
        name=agent.name,
        agent=stem,
        retrievers=tuple(sorted(r.ref for r in agent.retrievers)),
        downstream_consumers=tuple(sorted(enriched.child_map.get(stem, []))),
    )


def list_agent_display_rows(
    project_root: str | Path,
    *,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None = None,
    publish_profile_env: bool = True,
    list_selector: str | None = None,
) -> list[tuple[str, list[str]]]:
    """Sorted agent names with tag lists (for CLI / docs)."""
    _root, manifest, allowed = _load_list_manifest(
        project_root,
        target=target,
        profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
        profile=profile,
        cli_vars=cli_vars,
        publish_profile_env=publish_profile_env,
        list_selector=list_selector,
    )
    names = sorted(manifest.agents)
    if allowed is not None:
        names = [n for n in names if n in allowed]
    return [(n, list(manifest.agents[n].tags)) for n in names]


def list_project(
    project_root: str | Path,
    *,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None = None,
    by_tags: bool = False,
    publish_profile_env: bool = True,
    list_selector: str | None = None,
    filter_agent: str | None = None,
) -> list[str] | dict[str, list[str]] | AgentWiringView:
    """Return agent names, tag map, or an :class:`AgentWiringView` when *filter_agent* is set."""
    if filter_agent and filter_agent.strip():
        if by_tags:
            raise ValueError(
                "Cannot combine --tags with --agent. Omit --tags to list the agent's own "
                "components (prompts, sources, exposures)."
            )
        return list_agent_wiring(
            project_root,
            filter_agent=filter_agent,
            target=target,
            profiles_dir=profiles_dir,
            profile=profile,
            cli_vars=cli_vars,
            publish_profile_env=publish_profile_env,
            list_selector=list_selector,
        )

    _root, manifest, allowed = _load_list_manifest(
        project_root,
        target=target,
        profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
        profile=profile,
        cli_vars=cli_vars,
        publish_profile_env=publish_profile_env,
        list_selector=list_selector,
    )

    if by_tags:
        tag_to_agents: dict[str, list[str]] = {}
        for name in sorted(manifest.agents):
            if allowed is not None and name not in allowed:
                continue
            ar = manifest.agents[name]
            if not ar.tags:
                tag_to_agents.setdefault("(untagged)", []).append(name)
            else:
                for t in ar.tags:
                    tag_to_agents.setdefault(t, []).append(name)
        return {tag: sorted(agents) for tag, agents in sorted(tag_to_agents.items())}

    names = sorted(manifest.agents.keys())
    if allowed is not None:
        names = [n for n in names if n in allowed]
    return names


def list_inventory(
    project_root: str | Path,
    *,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    cli_vars: dict[str, object] | None = None,
    list_selector: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Agents and workflows as plain dicts for ``abt list --json``; the selector narrows agents only."""
    _root, manifest, allowed = _load_list_manifest(
        project_root,
        target=target,
        profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
        cli_vars=cli_vars,
        list_selector=list_selector,
    )
    agents = [
        {"name": n, "description": manifest.agents[n].description, "tags": list(manifest.agents[n].tags)}
        for n in sorted(manifest.agents)
        if allowed is None or n in allowed
    ]
    workflows = [
        {"name": n, "description": wf.description, "tags": list(wf.tags), "entrypoint": wf.trigger is not None}
        for n, wf in sorted(manifest.workflows.items())
    ]
    return {"agents": agents, "workflows": workflows}


__all__ = [
    "AgentWiringView",
    "list_agent_display_rows",
    "list_agent_wiring",
    "list_inventory",
    "list_project",
]
