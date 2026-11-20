"""Source provider registry and discovery."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from abt.contracts.protocols import SourceProvider
from abt.contracts.registry import PluginRegistry
from abt.packages.discovery import provider_dirs_for_active_project

_SOURCE_PROVIDER_ATTR = "__abt_source_provider_type__"
_ENTRYPOINT_GROUP = "abt.source_providers"

_SOURCE_THREAD_KEY_ATTR = "__abt_source_thread_key_type__"
_THREAD_KEY_ENTRYPOINT_GROUP = "abt.source_thread_keys"


def source_provider(type_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator to expose a project-level source provider."""
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("source_provider requires a non-empty type_name")

    def _decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, _SOURCE_PROVIDER_ATTR, normalized)
        return fn

    return _decorate


def format_thread_key(source_type: str, scope_id: str, thread_id: str) -> str:
    """Return the canonical ``{source_type}:{scope_id}:{thread_id}`` checkpoint/dedup key.

    Single choke point for a format three call sites independently spelled out
    (``slack_thread_key``, ``watch.models.event_thread_key``, and the dedup key
    in ``watch.runner``) — a future change to the separator or field order only
    needs to happen here instead of staying in sync across all three by hand.
    """
    return f"{source_type}:{scope_id}:{thread_id}"


def source_thread_key(type_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator to register a thread_key callable for a source type.

    The decorated function must accept ``*, credentials, config`` keyword
    arguments and return ``str | None``.  A ``None`` return means "no natural
    thread boundary for this invocation" (e.g. missing required config fields).

    Example::

        @source_thread_key("slack_thread")
        def slack_thread_key(*, credentials, config) -> str | None:
            ch = str(config.get("channel_id", "")).strip()
            ts = str(config.get("thread_ts", "")).strip()
            return f"slack:{ch}:{ts}" if ch and ts else None
    """
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("source_thread_key requires a non-empty type_name")

    def _decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, _SOURCE_THREAD_KEY_ATTR, normalized)
        return fn

    return _decorate


def _is_source_like(obj: Any) -> bool:
    return callable(obj) or (hasattr(obj, "fetch") and callable(obj.fetch))


def _is_callable(obj: Any) -> bool:
    return callable(obj)


def _project_provider_ok(attr: Any, _typ: str) -> bool:
    return _is_source_like(attr)


def _project_thread_key_ok(attr: Any, _typ: str) -> bool:
    return callable(attr)


_SOURCE_REGISTRY = PluginRegistry[SourceProvider](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_SOURCE_PROVIDER_ATTR,
    module_prefix="_abt_provider",
    module_kind="provider",
    entrypoint_accept=_is_source_like,
    project_accept=_project_provider_ok,
)

_SOURCE_THREAD_KEY_REGISTRY = PluginRegistry[Callable](
    entry_point_group=_THREAD_KEY_ENTRYPOINT_GROUP,
    attr_mark=_SOURCE_THREAD_KEY_ATTR,
    module_prefix="_abt_provider",
    module_kind="provider",
    entrypoint_accept=_is_callable,
    project_accept=_project_thread_key_ok,
)


def resolve_source_provider(
    type_name: str,
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> SourceProvider | None:
    """Resolve provider by type name.

    Project-level providers override entry-point providers.
    Pass *project_root* explicitly to avoid relying on ``ABT_PROJECT_ROOT`` env var
    in concurrent multi-project scenarios.
    """
    return _SOURCE_REGISTRY.resolve(
        type_name,
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


def list_source_provider_types(
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> list[str]:
    """Every source ``type:`` with a resolvable provider (built-in, entry point, or project-local)."""
    return sorted(
        _SOURCE_REGISTRY.list_available(
            providers_dir=providers_dir,
            package_provider_dirs=provider_dirs_for_active_project(project_root),
        )
    )


def resolve_source_thread_key_fn(
    type_name: str,
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> Callable | None:
    """Resolve the thread_key callable for *type_name*, or ``None`` if none registered."""
    return _SOURCE_THREAD_KEY_REGISTRY.resolve(
        type_name,
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


__all__ = [
    "SourceProvider",
    "list_source_provider_types",
    "resolve_source_provider",
    "resolve_source_thread_key_fn",
    "source_provider",
    "source_thread_key",
]
