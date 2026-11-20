"""Per-project injectable runtime: MCP registry, agent config factories, model provider map.

When :data:`project_runtime_var` is unset, :func:`get_mcp_registry` falls back to the process
default :data:`abt.mcps.registry.mcp_registry` singleton (CLI / compile). :class:`AgentBuildTool`
attaches a dedicated :class:`ProjectRuntime` so concurrent projects do not share MCP state.

Model providers default to :data:`abt.llm_providers.MODEL_PROVIDERS` unless
:class:`ProjectRuntime` sets ``model_providers`` to a non-``None`` dict (full replacement for
that scope, still composed with ``abt.model_providers`` entry points in :func:`abt.llm_providers.create_model`).

``default_config_factories`` is stored in a :class:`~contextvars.ContextVar` so concurrent
invocations (e.g. parallel tests or multiple :class:`~abt.AgentBuildTool` instances on separate
threads) each maintain their own factory map without global stomping.
"""

from __future__ import annotations

import contextvars
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from abt.mcps.registry import MCPRegistry
from abt.mcps.registry import mcp_registry as _process_default_mcp_registry

#: Per-context agent factory registry when no :class:`ProjectRuntime` is active (CLI, tests).
#: Stored in a ContextVar so concurrent invocations do not stomp each other.
_default_config_factories_var: contextvars.ContextVar[dict[str, Callable[..., Awaitable[Any]]] | None] = (
    contextvars.ContextVar("abt.default_config_factories", default=None)
)

#: Per-context loaded manifest (exposed to handler seams so they can read compile-time data without
#: re-loading from disk). ``None`` when no manifest is active (e.g. ad-hoc tests).
_default_manifest_var: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "abt.default_manifest",
    default=None,
)


def set_process_default_config_factories(
    factories: dict[str, Callable[..., Awaitable[Any]]] | None,
) -> None:
    """Set the context-local factory map (used under :func:`reload_registry_from_manifest`)."""
    _default_config_factories_var.set(factories)


project_runtime_var: contextvars.ContextVar[ProjectRuntime | None] = contextvars.ContextVar(
    "abt.project_runtime",
    default=None,
)


@dataclass
class ProjectRuntime:
    """Scoped registries for one project / :class:`~abt.AgentBuildTool` instance."""

    mcp_registry: MCPRegistry = field(default_factory=MCPRegistry)
    config_factories: dict[str, Callable[..., Awaitable[Any]]] | None = None
    #: When not ``None``, :func:`abt.llm_providers.create_model` uses this dict instead of ``MODEL_PROVIDERS``.
    model_providers: dict[str, Callable[..., Any]] | None = None
    #: Compiled manifest active for this runtime (populated by :func:`reload_registry_from_manifest`).
    #: Handler seams read this to expose a read-only view to user handlers via :class:`HandlerApi`.
    manifest: Any | None = None


def get_mcp_registry() -> MCPRegistry:
    """Return the active MCP registry (context) or the process default singleton."""
    rt = project_runtime_var.get()
    if rt is not None:
        return rt.mcp_registry
    return _process_default_mcp_registry


def get_config_factories() -> dict[str, Callable[..., Awaitable[Any]]] | None:
    """Return agent config factories for the active runtime, or the context-local default."""
    rt = project_runtime_var.get()
    if rt is not None:
        return rt.config_factories
    return _default_config_factories_var.get()


def set_process_default_manifest(manifest: Any | None) -> None:
    """Set the context-local active manifest (used by CLI + :class:`AgentBuildTool`)."""
    _default_manifest_var.set(manifest)


def get_active_manifest() -> Any | None:
    """Return the active :class:`~abt.artifacts.models.WritableManifest`, if any."""
    rt = project_runtime_var.get()
    if rt is not None and rt.manifest is not None:
        return rt.manifest
    return _default_manifest_var.get()


def get_model_provider_map() -> dict[str, Callable[..., Any]]:
    """Return the model factory dict for :func:`abt.llm_providers.create_model` (context or global)."""
    rt = project_runtime_var.get()
    if rt is not None and rt.model_providers is not None:
        return rt.model_providers
    from abt.llm_providers import MODEL_PROVIDERS

    return MODEL_PROVIDERS


__all__ = [
    "ProjectRuntime",
    "get_active_manifest",
    "get_config_factories",
    "get_mcp_registry",
    "get_model_provider_map",
    "project_runtime_var",
    "set_process_default_config_factories",
    "set_process_default_manifest",
]
