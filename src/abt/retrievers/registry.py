"""Retriever provider registry (mirrors ``abt.context.registry``)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from abt.contracts.protocols import RetrieverProvider
from abt.contracts.registry import PluginRegistry
from abt.packages.discovery import provider_dirs_for_active_project

_RETRIEVER_PROVIDER_ATTR = "__abt_retriever_provider_type__"
_ENTRYPOINT_GROUP = "abt.retriever_providers"


def retriever_provider(type_name: str) -> Callable[[Any], Any]:
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("retriever_provider requires a non-empty type_name")

    def _decorate(obj: Any) -> Any:
        setattr(obj, _RETRIEVER_PROVIDER_ATTR, normalized)
        return obj

    return _decorate


def _is_retriever_provider_like(obj: Any) -> bool:
    return hasattr(obj, "retrieve") and callable(obj.retrieve)


def _project_retriever_ok(attr: Any, _typ: str) -> bool:
    return _is_retriever_provider_like(attr)


def _discover_builtin_retriever_providers() -> dict[str, RetrieverProvider]:
    from abt.retrievers import builtin_providers as bp

    return {
        "web_search": bp.web_search_retriever,
        "confluence_search": bp.confluence_search_retriever,
        "jira_search": bp.jira_search_retriever,
        "slack_search": bp.slack_search_retriever,
    }


_RETRIEVER_REGISTRY = PluginRegistry[RetrieverProvider](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_RETRIEVER_PROVIDER_ATTR,
    module_prefix="_abt_retriever_provider",
    module_kind="retriever_provider",
    entrypoint_accept=_is_retriever_provider_like,
    project_accept=_project_retriever_ok,
    load_builtins=_discover_builtin_retriever_providers,
)


def resolve_retriever_provider(
    type_name: str,
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> RetrieverProvider | None:
    return _RETRIEVER_REGISTRY.resolve(
        type_name,
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


def all_registered_retriever_provider_names(
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> frozenset[str]:
    return _RETRIEVER_REGISTRY.all_names(
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


__all__ = [
    "RetrieverProvider",
    "all_registered_retriever_provider_names",
    "resolve_retriever_provider",
    "retriever_provider",
]
