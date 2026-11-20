"""Load a Python module from a file path (tools, plugins, agent .py sources)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _isolated_hint(module_path: Path) -> str:
    # The host never has an @isolated_tool's libraries, so a top-level import of one always lands here.
    try:
        uses_isolated = "isolated_tool(" in module_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    return (
        "This module uses @isolated_tool: import the tool's libraries inside the function, not at module level. "
        if uses_isolated
        else ""
    )


def load_module_from_path(
    module_path: Path,
    *,
    module_prefix: str = "_abt_core",
    module_kind: str = "tool",
):
    spec = importlib.util.spec_from_file_location(f"{module_prefix}_{module_path.stem}", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to create import spec for {module_path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        raise RuntimeError(
            f"Failed to import {module_kind} module '{module_path}'. "
            "Check the module imports and optional extras. "
            f"{_isolated_hint(module_path)}"
            f"Original error: {exc}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            f"Failed while loading {module_kind} module "
            f"'{module_path}'.\n"
            "Inspect the module for runtime/import-time errors.\n"
            f"Original error: {exc}"
        ) from exc
    return module


def load_package_tools_module(tools_dir: Path, *, module_kind: str = "tool"):
    """Load a package ``tools/`` directory via ``__init__.py`` (supports relative imports)."""
    init_path = tools_dir / "__init__.py"
    if not init_path.is_file():
        raise RuntimeError(f"Package tools directory missing __init__.py: {tools_dir}")
    pkg_id = tools_dir.parent.name.replace("-", "_")
    mod_name = f"_abt_pkg_{pkg_id}_tools"
    spec = importlib.util.spec_from_file_location(
        mod_name,
        init_path,
        submodule_search_locations=[str(tools_dir.resolve())],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to create import spec for {init_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        raise RuntimeError(
            f"Failed to import package {module_kind} module '{init_path}'. Original error: {exc}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            f"Failed while loading package {module_kind} module '{init_path}'.\nOriginal error: {exc}"
        ) from exc
    return module


__all__ = ["load_module_from_path", "load_package_tools_module"]
