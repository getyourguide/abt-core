"""Compute the credential/MCP-source scope a compile selector actually needs.

Structural-only: every function here reads already-discovered agent data
(:class:`~abt.artifacts.compile_workflow.types.DiscoveryPhaseResult` and friends) —
no ``os.environ`` reads, no MCP source resolution, no network calls.
``agent_names=None`` means "no selector" (a full-project compile/doctor run) —
every helper returns ``None`` to signal "no scope computed". Runtime callers treat
``None`` as "validate everything"; a selector-less compile, ``abt doctor`` or ``abt test``
requires no credential namespace instead (see ``abt.commands.compile.compile_project``
and ``abt.bootstrap.bootstrap_project``).

Deliberately scoped to what a selected agent's own ``tools:`` declare (package-
shorthand credentials, MCP source names/env vars) — not to a workflow's declared
``sources``/``exposures``, which stay validated lazily at actual dispatch time
(already correctly gated by ``--dry-run``/``--skip-sources``/``--mock-sources``);
see :func:`required_credential_namespaces` for why.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from abt.exceptions import AbtError
from abt.project import ProjectContext

if TYPE_CHECKING:
    from abt.artifacts.models import WritableManifest


class _HasTools(Protocol):
    """Structural type shared by :class:`~abt.runtime.agent_node.AgentNode` (pre-compile,
    discovery-phase) and :class:`~abt.artifacts.models.AgentResource` (post-compile,
    manifest) — both carry ``tools`` via :class:`~abt.runtime.agent_spec.AgentSpecCore`."""

    tools: list[str]


def _tool_source_prefix(spec: str) -> str | None:
    """Return the ``source`` half of a ``source__tool_name`` tool spec, or ``None``."""
    if "__" not in spec:
        return None
    prefix, _, rest = spec.partition("__")
    if not prefix or not rest:
        return None
    return prefix


def required_mcp_source_names(
    nodes: Mapping[str, _HasTools],
    agent_names: Iterable[str] | None,
    mcp_source_names: Iterable[str],
) -> frozenset[str] | None:
    """Registered MCP sources the selected agents' ``tools`` actually reference."""
    if agent_names is None:
        return None
    known = set(mcp_source_names)
    out: set[str] = set()
    for name in agent_names:
        node = nodes.get(name)
        if node is None:
            continue
        for spec in node.tools or []:
            prefix = _tool_source_prefix(spec)
            if prefix in known:
                out.add(prefix)
    return frozenset(out)


def required_credential_namespaces(
    nodes: Mapping[str, _HasTools],
    agent_names: Iterable[str] | None,
    *,
    package_shorthands: Iterable[str],
) -> frozenset[str] | None:
    """``profiles.yaml`` ``credentials:`` namespaces the selected agents' own tools need.

    Only package-shorthand tool specs (e.g. ``atlassian__confluence_search``, matched against
    *package_shorthands* — installed package catalogs, distinct from MCP sources)
    count — the namespace is the shorthand itself. Deliberately does **not** include
    a workflow's declared ``sources``/``exposures``: those are dispatch-time concerns
    already gated correctly by their own lazy ``profile.get_credentials(...)`` calls
    (``sources/__init__.py``, ``exposures/dispatcher.py``) at the moment a source/exposure
    is actually fetched/dispatched — which depends on flags (``--dry-run``,
    ``--skip-sources``, ``--mock-sources``) not known this early. A compile-selector
    agent name is also ambiguous — many workflows can reuse the same head agent for
    different wiring scenarios — so attributing a workflow's exposures to "this agent
    is selected" over-scopes for plain ``abt run``/``abt compile`` on that agent.
    """
    if agent_names is None:
        return None
    shorthands = set(package_shorthands)
    out: set[str] = set()
    for name in agent_names:
        node = nodes.get(name)
        if node is None:
            continue
        for spec in node.tools or []:
            prefix = _tool_source_prefix(spec)
            if prefix in shorthands:
                out.add(prefix)
    return frozenset(out)


@dataclass(slots=True, frozen=True)
class RequiredScope:
    """What one compile selector needs — ``None`` fields mean "no selector, need everything"."""

    mcp_source_names: frozenset[str] | None
    credential_namespaces: frozenset[str] | None
    env_var_names: frozenset[str] | None


def _build_scope(nodes: Mapping[str, _HasTools], agent_scope: Iterable[str] | None, root: Path) -> RequiredScope:
    from abt.mcps.registry import mcp_registry
    from abt.packages.catalog import load_project_package_catalogs

    mcp_names = required_mcp_source_names(nodes, agent_scope, mcp_registry.source_names)
    namespaces = required_credential_namespaces(
        nodes, agent_scope, package_shorthands=load_project_package_catalogs(root).keys()
    )
    env_vars = None if mcp_names is None else mcp_registry.declared_env_var_names(mcp_names)
    return RequiredScope(mcp_source_names=mcp_names, credential_namespaces=namespaces, env_var_names=env_vars)


def compute_required_scope_for_selector(
    root: Path,
    compile_selector: str | None,
    *,
    project_ctx: ProjectContext | None = None,
    cli_vars: dict[str, Any] | None = None,
) -> RequiredScope:
    """Determine required credential/MCP scope for *compile_selector*, before any profile is active.

    Runs the same structural discovery + selective phases the real compile workflow
    uses (agent/workflow/source/exposure parsing, ``-s``/``-w`` closure) — neither
    touches credentials — purely to answer "what does this selection need" before
    :func:`~abt.runtime_context.safe_activate_project` resolves anything. The real
    compile that follows re-runs (and reuses) the identical, cheap structural parse;
    this only avoids the chicken-and-egg problem of needing the manifest to know
    what to activate, and the profile to compile.
    """
    from abt.artifacts.compile_workflow.phase_discovery import run_discovery_phase
    from abt.artifacts.compile_workflow.phase_selective import run_selective_phase
    from abt.artifacts.compile_workflow.types import CompileRequest
    from abt.contracts.events import EventBus, event_bus_scope_cm

    # abt.yaml is rendered with ``cli_vars``, so the pre-pass must see the same ``--vars`` as the compile.
    request = CompileRequest(
        project_root=root,
        compile_selector=compile_selector,
        project_ctx=project_ctx,
        cli_vars=cli_vars,
    )
    # The compile that follows reports discovery warnings. Silence this pre-pass so they print once.
    with event_bus_scope_cm(EventBus()):
        discovery = run_discovery_phase(request)
    selective = run_selective_phase(discovery, compile_selector=compile_selector, compile_prompt_stem=None)
    agent_scope = selective.agents_to_compile_fully if selective.selective_consumers is not None else None
    return _build_scope(discovery.nodes, agent_scope, root)


def required_scope_from_manifest(
    manifest: WritableManifest, root: Path, *, agent_names: Iterable[str] | None = None
) -> RequiredScope:
    """Compute required scope directly from an already-compiled manifest.

    Cheaper and more robust than :func:`compute_required_scope_for_selector` for any
    caller that already has the compiled (and, for a selector-scoped compile, already
    agent-narrowed) manifest in hand — e.g. re-activating the profile on a different
    thread/task than the one bootstrap ran on (``ContextVar``s don't cross that
    boundary). Defaults to every *compiled* agent in *manifest* (a selector-scoped compile
    keeps the rest as not-compiled stubs, so its compiled set **is** the selection) — pass *agent_names* explicitly when
    *manifest* covers more ground than the one invocation actually needs (e.g. a
    long-lived ``abt watch`` process holding the whole project's manifest, invoking
    one named agent at a time).
    """
    names = list(agent_names) if agent_names is not None else [n for n, a in manifest.agents.items() if a.compiled]
    return _build_scope(manifest.agents, names, root)


_UNSCOPED = RequiredScope(mcp_source_names=None, credential_namespaces=None, env_var_names=None)
_NOTHING_REQUIRED = RequiredScope(
    mcp_source_names=frozenset(), credential_namespaces=frozenset(), env_var_names=frozenset()
)


def _safe(fn: Callable[[], RequiredScope], *, what: str, selector_present: bool = False) -> RequiredScope:
    """Never raise — fall back to "no scoping" (validate everything).
    Any failure here (bad selector, DAG error, project not
    fully set up — e.g. a caller that mocks the real compile step) means the real compile
    that follows will surface the same error properly if it's real.

    When a selector *was* supplied, the fallback silently restores the unscoped behavior, where
    an unrelated MCP source can block the run, so it warns instead of debugs —
    the failure is otherwise invisible at default verbosity.

    Except: a :class:`ValueError` or :class:`~abt.exceptions.AbtError` here means the selection or
    project is structurally invalid (unknown agent/workflow name, a broken workflow edge, `tag:`/`workflow:` used on the wrong path, a malformed
    `workflow:` sigil, ...) — precisely the errors :mod:`abt.selector` and
    :func:`~abt.artifacts.compile_workflow.phase_selective.run_selective_phase` raise. The real
    compile that follows re-runs this exact structural parse and will raise the very same
    error, so the command is about to abort with its own clean message anyway — nothing is
    actually "falling back" to unscoped validation in that case, and warning about it is just
    noise ahead of the real error. Any other exception type (a genuine bug, an unset-up
    project, a mocked compile step that never reruns the parse) means the fallback might
    actually be acted upon, so that case still warns. A structurally invalid project requires
    no credential at all: unscoped validation would resolve every ``env_var()`` first, so an unset
    API key would surface instead of the selector error (and fail ``--dry-run``, which needs none).
    """
    from abt.log import get_logger

    logger = get_logger(__name__)
    try:
        return fn()
    except Exception as exc:
        # Kept comfortably under the line limit on purpose: `ruff format` re-joins implicit
        # string concatenation, so a wrapped one-liner would snap back to exactly 120 columns.
        message = "Could not determine required scope (%s); falling back to validating every source: %s"
        invalid = isinstance(exc, (ValueError, AbtError))
        if selector_present and not invalid:
            logger.warning(message, what, exc)
        else:
            logger.debug(message, what, exc)
        return _NOTHING_REQUIRED if selector_present and invalid else _UNSCOPED


def safe_compute_required_scope_for_selector(
    root: Path,
    compile_selector: str | None,
    *,
    project_ctx: ProjectContext | None = None,
    cli_vars: dict[str, Any] | None = None,
) -> RequiredScope:
    """Like :func:`compute_required_scope_for_selector`, but never raises — see :func:`_safe`."""
    return _safe(
        lambda: compute_required_scope_for_selector(root, compile_selector, project_ctx=project_ctx, cli_vars=cli_vars),
        what=f"selector={compile_selector!r}",
        # Same "is there a selector" test `_build_selective_compile_consumers` uses: an empty
        # or whitespace-only string never narrows anything, so it isn't a selector here either.
        selector_present=(compile_selector or "").strip() != "",
    )


def safe_required_scope_from_manifest(
    manifest: WritableManifest, root: Path, *, agent_names: Iterable[str] | None = None
) -> RequiredScope:
    """Like :func:`required_scope_from_manifest`, but never raises — see :func:`_safe`."""
    return _safe(lambda: required_scope_from_manifest(manifest, root, agent_names=agent_names), what="from manifest")
