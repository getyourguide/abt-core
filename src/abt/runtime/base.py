"""Shared runtime helpers and project-path resolution."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from abt.contracts.tools import PROJECT_TOOL_ORIGIN, package_origin
from abt.infra.io.path_resolution import resolve_package_root
from abt.infra.module_loader import load_module_from_path
from abt.llm_providers import create_model
from abt.log import get_logger
from abt.packages.discovery import package_tool_directories
from abt.runtime.tool_registry import ToolRegistry, declared_tool_names
from abt.runtime_context import get_profile, get_project_config

logger = get_logger(__name__)


def _ctx():
    from abt.project import active_project_context

    return active_project_context()


def get_project_root() -> Path:
    ctx = _ctx()
    if ctx is not None:
        return ctx.project_root
    raw = os.environ.get("ABT_PROJECT_ROOT")
    if raw:
        # ``.absolute()`` keeps a symlinked root logical (git-sync rotation safe).
        return Path(raw).absolute()
    return Path.cwd().absolute()


def _project_dir(attr: str, default_rel: str) -> Path:
    """``paths.<x>`` from the active :class:`~abt.project.ProjectContext`, else ``<root>/<default>``.

    ``.absolute()`` (not ``.resolve()``): a long-running dispatch must not have this path collapse
    into a git-sync worktree that gets rotated/pruned mid-run.
    """
    ctx = _ctx()
    if ctx is not None:
        return getattr(ctx, attr)
    return (get_project_root() / default_rel).absolute()


def get_tools_dir() -> Path:
    return _project_dir("tools_dir", "tools")


def get_contracts_dir() -> Path:
    """Directory of Pydantic output contracts (``output_schema`` dotted paths)."""
    return _project_dir("contracts_dir", "contracts")


def get_providers_dir() -> Path:
    """Directory of project-local plugin overrides (sources, exposures, checkpoint backends, ...)."""
    return _project_dir("providers_dir", "providers")


def get_package_root() -> Path:
    cfg = get_project_config()
    override = cfg.package_root or os.environ.get("PACKAGE_ROOT")
    return resolve_package_root(override, get_project_root())


def get_external_dir() -> Path:
    """``paths.external`` (default ``<project_root>/external``) — same as ``ProjectContext.external_dir``."""
    return _project_dir("external_dir", "external")


def discover_tools(tools_dir: Path | None = None, *, project_root: Path | None = None) -> ToolRegistry:
    """Discover LangChain ``@tool`` instances from the project tools dir and packages.

    A module that fails to import is skipped with a warning and recorded in ``load_errors``, so one
    broken tool file does not fail agents that never use it (see :class:`ToolRegistry`).
    """
    from abt.infra.module_loader import load_package_tools_module

    primary = tools_dir or get_tools_dir()
    package_roots = package_tool_directories(project_root or get_project_root())
    out = ToolRegistry()
    if primary.is_dir():
        _discover_tools_in_dir(primary, origin=PROJECT_TOOL_ORIGIN, registry=out)
    for root in package_roots:
        if not root.is_dir():
            continue
        origin = package_origin(root.parent.name)
        if (root / "__init__.py").is_file():
            try:
                mod = load_package_tools_module(root)
            except RuntimeError as exc:
                out.record_load_error(exc, tool_names=declared_tool_names(sorted(root.glob("*.py"))))
                continue
            out.add_module_tools(mod, origin=origin, file="__init__.py")
        else:
            _discover_tools_in_dir(root, origin=origin, registry=out)
    return out


def _discover_tools_in_dir(root: Path, *, origin: str, registry: ToolRegistry) -> None:
    for file_path in sorted(root.glob("*.py")):
        if file_path.name.startswith("_") or file_path.name == "__init__.py":
            continue
        try:
            mod = load_module_from_path(file_path)
        except RuntimeError as exc:
            registry.record_load_error(exc, tool_names=declared_tool_names([file_path]))
            continue
        registry.add_module_tools(mod, origin=origin, file=file_path.name)


def get_model(
    model_id: str | None = None,
    *,
    subagent: bool = False,
    extra_model_kwargs: dict[str, Any] | None = None,
):
    """Build a chat model from the active profile (set by AgentBuildTool / CLI)."""
    profile = get_profile()
    return create_model(profile, model_id=model_id, subagent=subagent, extra_model_kwargs=extra_model_kwargs)
