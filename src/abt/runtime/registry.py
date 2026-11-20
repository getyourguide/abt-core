"""Agent config registry: load from manifest, resolve by name."""

from __future__ import annotations

from pathlib import Path

import abt.runtime.project_runtime as _prt
from abt.exceptions import AbtError
from abt.infra.run_sync import run_coro_sync
from abt.log import get_logger
from abt.runtime.config import AgentConfig
from abt.runtime.config_scanner import scan_agent_configs_from_manifest

logger = get_logger(__name__)

__all__ = [
    "aget_config",
    "get_config",
    "reload_registry_from_manifest",
]


def reload_registry_from_manifest(
    manifest: object,
    *,
    project_root: Path,
    runtime: _prt.ProjectRuntime | None = None,
) -> None:
    """Populate the config registry from a compiled ``WritableManifest``.

    When *runtime* is provided (e.g. :class:`~abt.AgentBuildTool`), factories are stored on
    that object and resolved via :data:`abt.runtime.project_runtime.project_runtime_var`.
    Otherwise the context-local :func:`~abt.runtime.project_runtime.set_process_default_config_factories`
    is updated (CLI / tests).
    """
    factories = scan_agent_configs_from_manifest(manifest, project_root=project_root)
    if runtime is not None:
        runtime.config_factories = factories
        runtime.manifest = manifest
    else:
        _prt.set_process_default_config_factories(factories)
        _prt.set_process_default_manifest(manifest)
    logger.info("[CONFIG] Registry reloaded with %d factories", len(factories))


def _ensure_registry_loaded() -> None:
    if _prt.get_config_factories() is None:
        raise AbtError(
            "Agent registry not initialized. Call reload_registry_from_manifest() first (usually via AgentBuildTool).",
            code="E_REGISTRY_NOT_INITIALIZED",
            exit_code=1,
        )


async def aget_config(
    name: str,
    *,
    run_results_dir: Path | None = None,
) -> AgentConfig:
    """Return a declarative config by name (await MCP tool loading for subagents).

    *run_results_dir* is forwarded to the factory so it can build the correct
    ``FilesystemBackend`` routes and skill paths.  When ``None``, the factory
    falls back to :func:`~abt.infra.io.workspace.get_agent_run_dir`.
    """
    _ensure_registry_loaded()
    logger.info("[CONFIG] Resolving agent config: name=%r", name)
    factories = _prt.get_config_factories()
    if factories is None:
        raise RuntimeError("Agent config factories unavailable after registry check")
    factory = factories.get(name)
    if not factory:
        raise AbtError(f"Unknown agent: {name!r}", code="E_UNKNOWN_AGENT", exit_code=1)
    cfg = await factory(run_results_dir)
    logger.debug(
        "[CONFIG] Resolved %r: tools=%d subagents=%d model=%s",
        name,
        len(cfg.tools),
        len(cfg.subagents),
        cfg.model_id or "default",
    )
    return cfg


def get_config(
    name: str,
    *,
    run_results_dir: Path | None = None,
) -> AgentConfig:
    """Return a declarative config by name.

    When no event loop is running, this runs the async factory via ``asyncio.run``.
    When already inside a running loop, use :func:`aget_config` instead.
    """
    return run_coro_sync(
        lambda: aget_config(name, run_results_dir=run_results_dir),
        err_if_loop=("get_config() cannot be used when an event loop is running; use await aget_config() instead."),
    )
