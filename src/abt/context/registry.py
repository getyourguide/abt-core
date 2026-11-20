"""Context provider registry and discovery (project plugins, builtins, entry points)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from abt.contracts.protocols import ContextProvider
from abt.contracts.registry import PluginRegistry
from abt.packages.discovery import provider_dirs_for_active_project

_CONTEXT_PROVIDER_ATTR = "__abt_context_provider_type__"
_ENTRYPOINT_GROUP = "abt.context_providers"


def context_provider(type_name: str) -> Callable[[Any], Any]:
    """Decorator to expose a project-level context provider from ``providers/*.py``."""
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("context_provider requires a non-empty type_name")

    def _decorate(obj: Any) -> Any:
        setattr(obj, _CONTEXT_PROVIDER_ATTR, normalized)
        return obj

    return _decorate


def _is_context_provider_like(obj: Any) -> bool:
    return hasattr(obj, "fetch") and callable(obj.fetch)


def _project_context_provider_ok(attr: Any, _typ: str) -> bool:
    return _is_context_provider_like(attr)


def _discover_builtin_context_providers() -> dict[str, ContextProvider]:
    """Only zero-dep providers live in ``abt.context``.

    Adapter-backed providers (Confluence, GitHub) self-register via the
    ``abt.context_providers`` entry-point group from ``abt.adapters.*``.
    """
    from abt.context import builtin_providers as bp

    return {"s3": bp.s3_context_provider}


_CONTEXT_REGISTRY = PluginRegistry[ContextProvider](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_CONTEXT_PROVIDER_ATTR,
    module_prefix="_abt_context_provider",
    module_kind="context_provider",
    entrypoint_accept=_is_context_provider_like,
    project_accept=_project_context_provider_ok,
    load_builtins=_discover_builtin_context_providers,
)


def resolve_context_provider(
    type_name: str,
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> ContextProvider | None:
    """Resolve provider by type name. Project-level plugins override builtins and entry points."""
    return _CONTEXT_REGISTRY.resolve(
        type_name,
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


def all_registered_context_provider_names(
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> frozenset[str]:
    """Union of provider type names from project scan, builtins, and entry points."""
    return _CONTEXT_REGISTRY.all_names(
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


__all__ = [
    "ContextProvider",
    "all_registered_context_provider_names",
    "context_provider",
    "resolve_context_provider",
]
