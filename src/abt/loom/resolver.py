"""Resolve upstream agents from peer project manifests via abt_loom.yaml."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from abt.artifacts.models import AgentResource
from abt.exceptions import CompilationError
from abt.log import get_logger
from abt.loom.loaders import load_manifest_data
from abt.loom.schema import LoomConfig, ProjectEntry, find_loom_config, load_loom_config
from abt.runtime.agent_spec import LoomRemoteSpec

logger = get_logger(__name__)

#: Origin prefix stamped on every agent resolved through loom (``loom:<upstream>``).
#: This module owns the format; use :func:`is_loom_origin` everywhere else.
LOOM_ORIGIN_PREFIX = "loom:"


def is_loom_origin(origin: object) -> bool:
    """True if *origin* marks a loom-resolved agent (imported or remote).

    The single predicate for "is this a cross-project capability edge?" — used by
    selective manifest filtering and the delegation builder so the two can't drift.
    """
    return str(origin or "").startswith(LOOM_ORIGIN_PREFIX)


def _validate_peer_agent_resource(
    raw: dict[str, Any], *, entry_name: str, agent_name: str, qualified_name: str
) -> AgentResource:
    """Validate one upstream manifest agent row into a typed :class:`AgentResource`.

    Round-tripping through the same model the manifest itself uses means a
    malformed or hand-edited upstream manifest row fails loudly here, instead
    of silently ``.get()``-defaulting field by field wherever the row is later
    consumed. ``name``/``origin``/``unique_id``/``source_path`` are always
    forced to the qualified/loom/synthetic values below, regardless of what
    the peer manifest says — the upstream row's own ``source_path`` is a path
    relative to the *upstream* project root, and resolving it against the
    *local* project root (what the shared ``AgentResource -> AgentNode``
    conversion does next) would silently point at an unrelated, likely
    nonexistent, local file. ``system_prompt`` alone gets a soft placeholder
    (empty string) so an older or hand-written peer manifest row that omits
    it still validates.
    """
    payload: dict[str, Any] = {
        "system_prompt": "",
        **raw,
        "name": qualified_name,
        "origin": f"{LOOM_ORIGIN_PREFIX}{entry_name}",
        "unique_id": f"agent.loom.{qualified_name}",
        "source_path": f"_loom_{qualified_name.replace('.', '_')}.md",
    }
    try:
        return AgentResource.model_validate(payload)
    except ValidationError as exc:
        raise CompilationError(
            f"Loom: upstream '{entry_name}.{agent_name}' has an invalid manifest row: {exc}",
            code="E_LOOM_INVALID_AGENT",
        ) from exc


def resolve_loom(project_root: Path) -> dict[str, AgentResource]:
    """Load abt_loom.yaml, fetch peer manifests, return qualified agent resources.

    Returns dict of {qualified_name: AgentResource} for agents that the
    current project references from peer projects.

    Returns empty dict if no abt_loom.yaml found (feature inactive).
    """
    loom_path = find_loom_config(project_root)
    if loom_path is None:
        return {}

    loom_root = loom_path.parent
    config = load_loom_config(loom_path)
    if not config.projects:
        return {}

    current_project = _identify_current_project(config, project_root, loom_root)
    result: dict[str, AgentResource] = {}

    for entry in config.projects:
        if entry.name == current_project:
            continue

        try:
            agents = _load_peer_agents(entry, loom_root=loom_root)
            entry_resources: dict[str, AgentResource] = {}
            for agent_name, raw in agents.items():
                qualified = f"{entry.name}.{agent_name}"
                resource = _validate_peer_agent_resource(
                    raw, entry_name=entry.name, agent_name=agent_name, qualified_name=qualified
                )
                if entry.mode == "remote":
                    # Remote: the manifest is used only for metadata (description). Execution
                    # goes over HTTP to the producer, so no MCP defs / secrets travel. Strip
                    # tools/middleware so the local build never tries to materialise them.
                    resource = resource.model_copy(
                        update={
                            "tools": [],
                            "middleware": None,
                            "loom_remote": LoomRemoteSpec(
                                endpoint=entry.endpoint.rstrip("/"),
                                agent_name=agent_name,
                                # Store the env var NAME, not its value — the token is
                                # resolved at runtime so no secret is baked into the
                                # manifest artifact.
                                auth_token_env=entry.auth.token_env if entry.auth else None,
                                timeout_seconds=entry.timeout_seconds,
                            ),
                        }
                    )
                entry_resources[qualified] = resource
        except FileNotFoundError as exc:
            if entry.optional:
                logger.warning("Loom: optional upstream '%s' unavailable: %s", entry.name, exc)
                continue
            raise CompilationError(
                f"Loom: upstream '{entry.name}' manifest not found: {exc}",
                code="E_LOOM_MANIFEST_MISSING",
            ) from exc
        except Exception as exc:
            if entry.optional:
                logger.warning("Loom: optional upstream '%s' failed: %s", entry.name, exc)
                continue
            raise CompilationError(
                f"Loom: upstream '{entry.name}' failed to load: {exc}",
                code="E_LOOM_LOAD_FAILED",
            ) from exc

        result.update(entry_resources)

    if result:
        _check_circular_refs(result, current_project)
        logger.info("Loom: resolved %d agent(s) from %d upstream(s)", len(result), len(config.projects) - 1)

    return result


def _check_circular_refs(loom_agents: dict[str, AgentResource], current_project: str | None) -> None:
    """Detect circular dependencies across the full upstream graph via DFS."""
    if not current_project:
        return

    # Build adjacency list: node -> list of dependency names
    graph: dict[str, list[str]] = {}
    for qname, resource in loom_agents.items():
        graph[qname] = [dep.name for dep in resource.activates if dep.name]

    # Add implicit edge: current_project depends on all loom agents
    graph[current_project] = list(loom_agents.keys())

    # DFS cycle detection
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {node: WHITE for node in graph}
    path: list[str] = []

    def _dfs(node: str) -> list[str] | None:
        color[node] = GRAY
        path.append(node)
        for neighbor in graph.get(node, []):
            if color.get(neighbor, WHITE) == GRAY:
                # Found a cycle — extract the cycle path
                cycle_start = path.index(neighbor)
                return [*path[cycle_start:], neighbor]
            if color.get(neighbor, WHITE) == WHITE:
                # Ensure the neighbor is in our color map
                if neighbor not in color:
                    color[neighbor] = WHITE
                result = _dfs(neighbor)
                if result is not None:
                    return result
        path.pop()
        color[node] = BLACK
        return None

    for node in list(graph.keys()):
        if color.get(node, WHITE) == WHITE:
            cycle = _dfs(node)
            if cycle is not None:
                cycle_str = " → ".join(cycle)
                raise CompilationError(
                    f"Loom: circular dependency detected: {cycle_str}",
                    code="E_LOOM_CIRCULAR",
                )


def _identify_current_project(config: LoomConfig, project_root: Path, loom_root: Path) -> str | None:
    """Find which project entry matches the current project_root."""
    resolved_root = project_root.resolve()
    for entry in config.projects:
        if entry.path:
            entry_path = (loom_root / entry.path).resolve()
            if entry_path == resolved_root:
                return entry.name
    return None


def _load_peer_agents(entry: ProjectEntry, *, loom_root: Path) -> dict[str, dict[str, Any]]:
    """Load and filter agents from a peer project manifest."""
    data = load_manifest_data(entry.manifest, project_root=loom_root)
    agents = data.get("agents", {})

    if entry.include:
        filtered = {k: v for k, v in agents.items() if k in entry.include}
        missing = set(entry.include) - set(filtered.keys())
        if missing:
            raise CompilationError(
                f"Loom: upstream '{entry.name}' does not contain agent(s): {sorted(missing)}. "
                f"Available: {sorted(agents.keys())[:20]}",
                code="E_LOOM_AGENT_NOT_FOUND",
            )
        agents = filtered
        for agent_name, resource in agents.items():
            access = resource.get("access", "private")
            if access != "public":
                raise CompilationError(
                    f"Loom: agent '{entry.name}.{agent_name}' has access='{access}' "
                    f"(must be 'public' to be consumed by other projects). "
                    f"Add 'access: public' to the agent's frontmatter in the upstream project.",
                    code="E_LOOM_ACCESS_DENIED",
                )
    else:
        agents = {k: v for k, v in agents.items() if v.get("access") == "public"}

    if entry.exclude:
        agents = {k: v for k, v in agents.items() if k not in entry.exclude}

    _check_staleness(data, entry)
    return agents


def _check_staleness(manifest_data: dict[str, Any], entry: ProjectEntry) -> None:
    """Warn if manifest is older than threshold."""
    metadata = manifest_data.get("metadata", {})
    generated_at = metadata.get("generated_at")
    if not generated_at:
        return
    try:
        ts = datetime.datetime.fromisoformat(generated_at)
        age = datetime.datetime.now(tz=datetime.UTC) - ts.replace(tzinfo=datetime.UTC)
        if age.days > entry.staleness_threshold_days:
            logger.warning(
                "Loom: upstream '%s' manifest is %dd old (threshold: %dd). Re-compile upstream project.",
                entry.name,
                age.days,
                entry.staleness_threshold_days,
            )
    except (ValueError, TypeError):
        pass
