"""Agent registry, config dataclass, and runtime factory.

Public API:
- ``AgentConfig`` — declarative definition of an agent (``runtime/config.py``)
- ``ToolingResolver`` / ``AgentTooling`` / ``FEW_SHOTS_LOAD_FROM_DISK`` — tool, skill, and few-shot resolution (``runtime/tooling_resolver.py``)
- ``get_config(name)`` — look up an agent config by name (sync; uses ``asyncio.run`` when no loop is running)
- ``aget_config(name)`` — same as ``get_config`` for use inside an async handler (no nested event loop)
- ``create_agent_from_config(config)`` — build a LangGraph agent from an AgentConfig (``runtime/agent_factory.py``)
- ``reload_registry_from_manifest(manifest, project_root=…)`` — populate registry from a compiled manifest (``runtime/registry.py``)

Sub-module layout (internals: import directly for faster load):
- ``runtime/config.py``        — ``AgentConfig``
- ``runtime/agent_factory.py`` — ``create_agent_from_config``
- ``runtime/registry.py``      — ``reload_registry_from_manifest``, ``aget_config``, ``get_config``
- ``runtime/project_runtime.py`` — ``ProjectRuntime``, context vars
- ``runtime/tooling_resolver.py`` — ``ToolingResolver``, ``AgentTooling``
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from abt.infra.compaction import CompactionSettings
    from abt.runtime.agent_factory import create_agent_from_config, create_deep_agent, lc_create_agent
    from abt.runtime.base import get_external_dir, get_model, get_package_root
    from abt.runtime.config import AgentConfig
    from abt.runtime.project_runtime import (
        ProjectRuntime,
        get_config_factories,
        get_mcp_registry,
        get_model_provider_map,
        project_runtime_var,
    )
    from abt.runtime.registry import aget_config, get_config, reload_registry_from_manifest
    from abt.runtime.tooling_resolver import FEW_SHOTS_LOAD_FROM_DISK, AgentTooling, ToolingResolver

__all__ = [
    "FEW_SHOTS_LOAD_FROM_DISK",
    "AgentConfig",
    "AgentTooling",
    "CompactionSettings",
    "ProjectRuntime",
    "ToolingResolver",
    "aget_config",
    "create_agent_from_config",
    "create_deep_agent",
    "get_config",
    "get_config_factories",
    "get_external_dir",
    "get_mcp_registry",
    "get_model",
    "get_model_provider_map",
    "get_package_root",
    "lc_create_agent",
    "project_runtime_var",
    "reload_registry_from_manifest",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentConfig": ("abt.runtime.config", "AgentConfig"),
    "CompactionSettings": ("abt.infra.compaction", "CompactionSettings"),
    "FEW_SHOTS_LOAD_FROM_DISK": ("abt.runtime.tooling_resolver", "FEW_SHOTS_LOAD_FROM_DISK"),
    "AgentTooling": ("abt.runtime.tooling_resolver", "AgentTooling"),
    "ToolingResolver": ("abt.runtime.tooling_resolver", "ToolingResolver"),
    "ProjectRuntime": ("abt.runtime.project_runtime", "ProjectRuntime"),
    "aget_config": ("abt.runtime.registry", "aget_config"),
    "create_agent_from_config": ("abt.runtime.agent_factory", "create_agent_from_config"),
    "create_deep_agent": ("abt.runtime.agent_factory", "create_deep_agent"),
    "get_config": ("abt.runtime.registry", "get_config"),
    "get_config_factories": ("abt.runtime.project_runtime", "get_config_factories"),
    "get_external_dir": ("abt.runtime.base", "get_external_dir"),
    "get_mcp_registry": ("abt.runtime.project_runtime", "get_mcp_registry"),
    "get_model": ("abt.runtime.base", "get_model"),
    "get_model_provider_map": ("abt.runtime.project_runtime", "get_model_provider_map"),
    "get_package_root": ("abt.runtime.base", "get_package_root"),
    "lc_create_agent": ("abt.runtime.agent_factory", "lc_create_agent"),
    "project_runtime_var": ("abt.runtime.project_runtime", "project_runtime_var"),
    "reload_registry_from_manifest": ("abt.runtime.registry", "reload_registry_from_manifest"),
}


def __getattr__(name: str) -> Any:
    try:
        module_name, attr = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    import importlib

    module = importlib.import_module(module_name)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))
