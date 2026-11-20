"""Transformer provider registry (post-agent output shaping; mirrors retrievers)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from abt.contracts.protocols import TransformerProvider
from abt.contracts.registry import PluginRegistry
from abt.packages.discovery import provider_dirs_for_active_project

_TRANSFORMER_PROVIDER_ATTR = "__abt_transformer_provider_type__"
_ENTRYPOINT_GROUP = "abt.transformer_providers"


class TransformBlockedError(Exception):
    """Raised when a transformer guardrail blocks dispatch (e.g. failed assert, PII block)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TransformSkippedError(Exception):
    """Raised when a transformer guardrail intentionally skips exposures without failing the run.

    Unlike :class:`TransformBlockedError`, this leaves ``result.ok`` untouched — the workflow's
    ``on_success`` handlers still fire and the run is not surfaced as an error, only exposure
    dispatch is short-circuited (e.g. ``on_fail: skip`` on ``assert``/``llm_guard``).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def transformer_provider(type_name: str) -> Callable[[Any], Any]:
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("transformer_provider requires a non-empty type_name")

    def _decorate(obj: Any) -> Any:
        setattr(obj, _TRANSFORMER_PROVIDER_ATTR, normalized)
        return obj

    return _decorate


def _is_transformer_provider_like(obj: Any) -> bool:
    return hasattr(obj, "transform") and callable(obj.transform)


def _project_transformer_ok(attr: Any, _typ: str) -> bool:
    return _is_transformer_provider_like(attr)


def _discover_builtin_transformer_providers() -> dict[str, TransformerProvider]:
    from abt.transformers import builtin_providers as bp

    return {
        "llm_rewrite": bp.llm_rewrite_transformer,
        "llm_guard": bp.llm_guard_transformer,
        "pii_redact": bp.pii_redact_transformer,
        "regex_replace": bp.regex_replace_transformer,
        "assert": bp.assert_transformer,
        "json_extract": bp.json_extract_transformer,
    }


_TRANSFORMER_REGISTRY = PluginRegistry[TransformerProvider](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_TRANSFORMER_PROVIDER_ATTR,
    module_prefix="_abt_transformer_provider",
    module_kind="transformer_provider",
    entrypoint_accept=_is_transformer_provider_like,
    project_accept=_project_transformer_ok,
    load_builtins=_discover_builtin_transformer_providers,
)


def resolve_transformer_provider(
    type_name: str,
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> TransformerProvider | None:
    return _TRANSFORMER_REGISTRY.resolve(
        type_name,
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


def all_registered_transformer_provider_names(
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> frozenset[str]:
    return _TRANSFORMER_REGISTRY.all_names(
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


__all__ = [
    "TransformBlockedError",
    "TransformSkippedError",
    "TransformerProvider",
    "all_registered_transformer_provider_names",
    "resolve_transformer_provider",
    "transformer_provider",
]
