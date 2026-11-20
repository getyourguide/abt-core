"""Resolve/validate MCP sources the compile selector's agents actually use.

Runs after ``selective`` (needs the ``-s``/``-w`` agent closure) and before the
credential-needing phases (``template_vars``/``context``). Unlike the old
in-``phase_discovery`` block this replaces, resolution is scoped to only the MCP
sources referenced by the selected agents — a whole-project compile (no selector)
still validates/prefetches/discovers every registered source, unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from abt.artifacts.compile_workflow.required_scope import required_mcp_source_names
from abt.artifacts.compile_workflow.types import DiscoveryPhaseResult, SelectivePhaseResult
from abt.exceptions import CompilationError, DuplicateToolNameError
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.mcps.registry import MCPRegistry
    from abt.packages.expander import PackageToolExpander

logger = get_logger(__name__)


def run_mcp_validation_phase(
    discovery: DiscoveryPhaseResult,
    selective: SelectivePhaseResult,
    *,
    live: bool,
) -> None:
    """Validate the required MCP sources and, when *live*, prefetch and discover their tools.

    A tool spec that names no MCP source fails in every compile; reaching the servers to list their
    tools (and to check tool names against those lists) is what *live* adds.

    Mutates ``discovery.discovered_tools`` in place so downstream phases (finalize)
    keep reading it from the same field as before this phase existed.
    """
    project_ctx = discovery.project_ctx
    if not project_ctx.mcps_dir.is_dir():
        from abt.mcps.registry import configure_mcp_sources

        # Discovery registers sources only when mcps/ exists, but ``abt.mcp_loaders`` plugins add theirs without it
        # (as the runtime does), and compile must know every source before it calls one unknown.
        configure_mcp_sources(project_ctx.mcps_dir, clear_existing=True, project_root=project_ctx.project_root)

    from abt.runtime.project_runtime import get_mcp_registry

    mreg = get_mcp_registry()
    agent_scope = selective.agents_to_compile_fully if selective.selective_consumers is not None else None
    required = required_mcp_source_names(discovery.nodes, agent_scope, mreg.source_names)
    if required is not None:
        logger.debug(
            "[COMPILE] Scoping MCP validation to %d source(s) referenced by the selector: %s",
            len(required),
            sorted(required),
        )

    if live:
        mreg.validate_sources_strict(only=required)
    else:
        _warn_unresolved_sources(mreg.validate_sources_lax(only=required))

    from abt.infra.config.settings import get_settings

    settings = get_settings()
    if live:
        if not settings.mock_external_context:
            mreg.prefetch_all_sources(timeout_seconds=settings.mcp_prefetch_timeout_seconds, only=required)
        discovery.discovered_tools = mreg.discover_all_tools(only=required)
    from abt.packages.expander import build_package_expander

    package_tools = build_package_expander(project_ctx.project_root, discovery.project_config.packages)
    agent_tools = {
        n: node.tools or [] for n, node in discovery.nodes.items() if agent_scope is None or n in agent_scope
    }
    check_mcp_tools(
        # A remote loom agent runs on its producer, against the producer's MCP sources.
        {n: specs for n, specs in agent_tools.items() if discovery.nodes[n].loom_remote is None},
        mreg,
        discovery.discovered_tools,
        package_tools=package_tools,
        project_root=project_ctx.project_root,
        # A mocked compile (``--dry-run``, ``ABT_MOCK_EXTERNAL_CONTEXT``) must not need reachable MCP servers.
        fail_on_discovery_errors=not settings.mock_external_context,
    )
    # Without ``live`` there are no discovered tools, so only ``source__*`` specs go unchecked there.
    check_tool_name_collisions(agent_tools, mreg.source_names, discovery.discovered_tools, package_tools=package_tools)


def _warn_unresolved_sources(unresolved: Mapping[str, list[str]]) -> None:
    """A compile that is not live never connects, so an unset credential is a heads-up here and a hard error where it is used."""
    from abt.contracts.events import CompileStep, emit

    for source, names in sorted(unresolved.items()):
        emit(
            CompileStep(
                message=f"⚠ MCP source {source!r} needs {', '.join(names)} (not set); "
                "runs that use it and --live compile will fail."
            )
        )


def _declared_packages_missing(project_root: Path) -> bool:
    from abt.packages.discovery import installed_package_roots
    from abt.packages.spec import load_abt_packages_spec

    return len(load_abt_packages_spec(project_root)) > len(installed_package_roots(project_root))


def _tool_problem(
    spec: str,
    registry: MCPRegistry,
    discovered_tools: Mapping[str, list[dict[str, str]]],
    failures: Mapping[str, str],
) -> str | None:
    """Why a run could not bind *spec* from its (registered) source, matched the way the runtime matches it."""
    from abt.mcps.registry import MCPRegistry

    invalid = registry.validate_specs([spec])
    if invalid:
        return invalid[0]
    source, _, tool = spec.partition("__")
    if tool == "*" or source not in discovered_tools or source in failures:
        return None
    server_tools = [SimpleNamespace(name=row["name"]) for row in discovered_tools[source]]
    if MCPRegistry._select_tools_for_specs(source, server_tools, {tool})[1]:
        return f"MCP source {source!r} has no tool {tool!r} (spec {spec!r})"
    return None


def check_mcp_tools(
    agent_tools: Mapping[str, list[str]],
    registry: MCPRegistry,
    discovered_tools: Mapping[str, list[dict[str, str]]],
    *,
    package_tools: PackageToolExpander,
    project_root: Path,
    fail_on_discovery_errors: bool = True,
) -> None:
    """Fail compile on what a run would hit: a spec naming no MCP source, and, once *discovered_tools* holds the
    servers' tool lists (a live compile), an MCP server whose tools could not be listed (unless
    *fail_on_discovery_errors* is false) or a spec naming a tool its server does not expose.

    *discovered_tools* is what :meth:`~abt.mcps.registry.MCPRegistry.discover_all_tools` returned (a plain mapping
    carries no ``failures``); tool names are only checked for the sources it holds.
    """
    from abt.packages.tool_specs import classify_tool_specs

    failures: Mapping[str, str] = getattr(discovered_tools, "failures", {})
    problems = [
        f"MCP source {name!r}: tool discovery failed — {reason}"
        for name, reason in sorted(failures.items())
        if fail_on_discovery_errors
    ]
    unknown_sources: list[str] = []
    unknown_names: set[str] = set()
    sources = set(registry.source_names)
    shorthands = frozenset(package_tools.catalogs)
    for agent, specs in sorted(agent_tools.items()):
        _, _, mcp_specs = classify_tool_specs(specs, package_shorthands=shorthands)
        for spec in mcp_specs:
            if (name := spec.partition("__")[0]) not in sources:
                unknown_names.add(name)
                unknown_sources.extend(f"agent {agent!r}: {error}" for error in registry.validate_specs([spec]))
            elif problem := _tool_problem(spec, registry, discovered_tools, failures):
                problems.append(f"agent {agent!r}: {problem}")
    if unknown_sources and _declared_packages_missing(project_root):
        from abt.contracts.events import CompileStep, emit

        # Until ``abt deps`` installs them, a declared package's ``shorthand__tool`` reads as an unknown MCP source,
        # and an uninstalled package's shorthand is unknown, so the sources are named for the reader to judge.
        emit(
            CompileStep(
                message=f"⚠ compile did not check {len(unknown_sources)} tool spec(s) against MCP sources "
                f"({', '.join(sorted(unknown_names))}): "
                "abt_packages.yml declares packages that are not installed (run `abt deps`)."
            )
        )
        unknown_sources = []
    problems += unknown_sources
    if problems:
        raise CompilationError(
            "MCP tool validation failed:\n- " + "\n- ".join(problems),
            code="E_MCP_TOOL_VALIDATION",
        )


def _bound_names(
    spec: str,
    sources: set[str],
    discovered_tools: dict[str, list[dict[str, str]]],
    package_tools: PackageToolExpander | None,
) -> list[tuple[str, tuple[str, str], str]]:
    """``(name, owner, label)`` for each tool *spec* binds; owner is ``("mcp", source)`` or ``("local", name)``."""
    source, _, tool = spec.partition("__")
    if not tool:
        return [(spec, ("local", spec), spec)]
    if package_tools is not None and source in package_tools.catalogs:
        return [(name, ("local", name), spec) for name in package_tools.expand_spec(spec).registry_tools]
    if source not in sources:
        return []
    names = [t["name"] for t in discovered_tools.get(source, [])] if tool == "*" else [tool]
    return [(name, ("mcp", source), f"{source}__{name}") for name in names]


def check_tool_name_collisions(
    agent_tools: dict[str, list],
    mcp_source_names: list[str],
    discovered_tools: dict[str, list[dict[str, str]]],
    *,
    package_tools: PackageToolExpander | None = None,
) -> None:
    """Fail compile when an MCP tool would reach the model under the same name as another of the agent's tools.

    MCP tools are bound under their bare server name, matched the way ``MCPRegistry`` matches
    specs (case, ``_`` and ``-`` ignored), so ``montecarlo__getAssetLineage`` collides with a local
    ``get_asset_lineage``. Local and package tools share one registry keyed by exact name, so they
    can't collide with each other. ``source__*`` expands to the discovered tools, if any.
    """
    from abt.mcps.registry import MCPRegistry

    sources = set(mcp_source_names)
    problems: list[str] = []
    for agent, specs in sorted(agent_tools.items()):
        bound: dict[str, dict[tuple[str, str], str]] = {}  # normalized name -> {owner: label}
        for spec in specs:
            if isinstance(spec, str):
                for name, owner, label in _bound_names(spec, sources, discovered_tools, package_tools):
                    bound.setdefault(MCPRegistry._norm_tool_key(name), {})[owner] = label
        for owners in bound.values():
            if len(owners) > 1 and any(kind == "mcp" for kind, _ in owners):
                problems.append(f"{agent}: {' and '.join(repr(s) for s in sorted(owners.values()))}")
    if problems:
        raise DuplicateToolNameError(
            "These tools would reach the model under the same name (MCP tools drop their "
            f"'<source>__' prefix): {'; '.join(problems)}. Keep one of each.",
            code="E_DUPLICATE_TOOL_NAME",
        )
