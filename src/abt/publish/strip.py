"""Strip a compiled manifest down to its publishable surface."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from abt.artifacts.models import WritableManifest


def strip_manifest_for_publish(
    manifest: WritableManifest,
    *,
    strip_prompts: bool = False,
) -> dict[str, Any]:
    """Return a minimal dict containing only public agents and essential metadata.

    The result is what consumers receive via loom — no internal prompts, contexts,
    workflows, or private agents leak. An agent the manifest's compile left not-compiled
    (see ``AgentResource.is_runnable``) is skipped rather than published hollow — callers
    should recompile a partial manifest before publishing (see
    :func:`~abt.commands.publish.publish_project`), but this guard holds even for a caller
    that skips that step.
    """
    public_agents: dict[str, dict[str, Any]] = {}
    for name, agent in manifest.agents.items():
        if agent.access != "public":
            continue
        if agent.origin != "local":
            continue
        if not agent.is_runnable:
            continue
        dumped = agent.model_dump(mode="json")
        dumped.pop("raw_system_prompt", None)
        dumped.pop("few_shots", None)
        dumped.pop("runtime_system_prompt_no_file_tools", None)
        dumped.pop("on_success", None)
        dumped.pop("on_failure", None)
        if strip_prompts:
            dumped["system_prompt"] = ""
            dumped["runtime_system_prompt"] = ""
        public_agents[name] = dumped

    public_names = set(public_agents)
    parent_map: dict[str, list[str]] = {}
    child_map: dict[str, list[str]] = {n: [] for n in public_names}
    for name in public_names:
        parents = [d for d in manifest.parent_map.get(name, []) if d in public_names]
        parent_map[name] = parents
        for p in parents:
            child_map[p].append(name)

    metadata = manifest.metadata.model_dump(mode="json")
    metadata["published_at"] = datetime.now(tz=UTC).isoformat()

    public_skill_names: set[str] = set()
    for agent in public_agents.values():
        public_skill_names.update(agent.get("skills") or [])

    skills = [s.model_dump(mode="json") for s in manifest.skills if s.name in public_skill_names]
    mcps = [m.model_dump(mode="json") for m in manifest.mcps]

    return {
        "metadata": metadata,
        "agents": public_agents,
        "parent_map": parent_map,
        "child_map": child_map,
        "skills": skills,
        "mcps": mcps,
    }
