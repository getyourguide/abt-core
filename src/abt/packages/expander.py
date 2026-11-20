"""Package tool spec expansion — ``provider:tool`` and ``provider:*`` wildcards."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from abt.packages.catalog import PackageCatalog, ToolCatalogEntry
from abt.packages.config import (
    PackageProjectConfig,
    component_allow_writes,
    is_component_enabled,
    resolve_package_project_config,
)


@dataclass
class ExpandResult:
    registry_tools: list[str] = field(default_factory=list)
    blocked_write_specs: list[str] = field(default_factory=list)
    invalid_specs: list[str] = field(default_factory=list)

    def merge(self, other: ExpandResult) -> None:
        self.registry_tools.extend(other.registry_tools)
        self.blocked_write_specs.extend(other.blocked_write_specs)
        self.invalid_specs.extend(other.invalid_specs)


def _parse_spec_segments(spec: str) -> list[str]:
    return [p.strip() for p in spec.split("__", 1) if p.strip()]


def package_spec_error(spec: str, catalog: PackageCatalog) -> str | None:
    """Return a human-readable error when *spec* is not a valid individual tool spec."""
    parts = _parse_spec_segments(spec)
    if len(parts) < 2 or parts[0] != catalog.shorthand:
        return None
    segment = parts[1]
    if segment == "*":
        return None
    if catalog.tool_by_name(segment) is None:
        return f"Unknown package tool {spec!r} in {catalog.package_id!r}"
    return None


def bare_package_tool_spec_error(spec: str, catalogs: dict[str, PackageCatalog]) -> str | None:
    """Return an error when *spec* is a bare package tool name (must use provider__tool)."""
    key = spec.strip()
    if not key or "__" in key:
        return None
    for catalog in catalogs.values():
        if catalog.tool_by_name(key) is None:
            continue
        return (
            f"Package tool {key!r} must use {catalog.shorthand}__{key} syntax "
            f"(bare tool names are not allowed for package tools)."
        )
    return None


def is_package_wildcard_spec(spec: str, catalog: PackageCatalog) -> bool:
    """Return True when *spec* is ``provider:*`` for *catalog*."""
    if package_spec_error(spec, catalog) is not None:
        return False
    parts = _parse_spec_segments(spec)
    return len(parts) == 2 and parts[1] == "*"


def parse_package_tool_name(spec: str, catalog: PackageCatalog) -> str | None:
    """Return manifest tool name when *spec* is a valid ``provider:tool`` spec."""
    if package_spec_error(spec, catalog) is not None:
        return None
    parts = _parse_spec_segments(spec)
    if len(parts) != 2:
        return None
    return parts[1]


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _include_tool(
    tool: ToolCatalogEntry,
    *,
    catalog: PackageCatalog,
    pkg_cfg: PackageProjectConfig,
) -> bool:
    return is_component_enabled(catalog, pkg_cfg, tool.component)


class PackageToolExpander:
    """Expand ``provider:tool`` and ``provider:*`` specs to runtime tool names."""

    def __init__(
        self,
        catalogs: dict[str, PackageCatalog],
        configs_by_id: dict[str, PackageProjectConfig],
    ) -> None:
        self._catalogs = catalogs
        self._configs_by_id = configs_by_id

    @property
    def catalogs(self) -> dict[str, PackageCatalog]:
        return self._catalogs

    def expand_spec(self, spec: str) -> ExpandResult:
        shorthand = spec.split("__", 1)[0].strip()
        catalog = self._catalogs.get(shorthand)
        if catalog is None:
            return ExpandResult()
        pkg_cfg = resolve_package_project_config(catalog, self._configs_by_id)
        if not pkg_cfg.enabled:
            return ExpandResult(invalid_specs=[f"Package {catalog.package_id!r} is disabled in config.packages"])
        error = package_spec_error(spec, catalog)
        if error is not None:
            return ExpandResult(invalid_specs=[error])
        if is_package_wildcard_spec(spec, catalog):
            return self._expand_wildcard(catalog, pkg_cfg)
        tool_name = parse_package_tool_name(spec, catalog)
        assert tool_name is not None
        tool = catalog.tool_by_name(tool_name)
        assert tool is not None
        result = ExpandResult()
        if tool.access == "write":
            if not component_allow_writes(catalog, pkg_cfg, tool.component):
                result.blocked_write_specs.append(spec)
                return result
        if _include_tool(tool, catalog=catalog, pkg_cfg=pkg_cfg):
            result.registry_tools.append(tool.name)
        return result

    def _expand_wildcard(
        self,
        catalog: PackageCatalog,
        pkg_cfg: PackageProjectConfig,
    ) -> ExpandResult:
        """Expand ``provider:*`` to enabled tools; write tools require allow_writes."""
        result = ExpandResult()
        for comp_name in catalog.components:
            if not is_component_enabled(catalog, pkg_cfg, comp_name):
                continue
            for tool in catalog.components[comp_name].tools:
                if tool.access == "write" and not component_allow_writes(catalog, pkg_cfg, tool.component):
                    continue
                result.registry_tools.append(tool.name)
        return result

    def expand_specs(self, specs: list[str]) -> ExpandResult:
        merged = ExpandResult()
        for spec in specs:
            merged.merge(self.expand_spec(spec))
        merged.registry_tools = _dedupe_preserve(merged.registry_tools)
        merged.blocked_write_specs = _dedupe_preserve(merged.blocked_write_specs)
        merged.invalid_specs = _dedupe_preserve(merged.invalid_specs)
        return merged


def build_package_expander(project_root: Any, packages: Mapping[str, Any] | None) -> PackageToolExpander:
    """Expander for *project_root*'s installed packages under the compiled ``config.packages``."""
    from pathlib import Path

    from abt.packages.catalog import load_project_package_catalogs
    from abt.packages.config import load_project_package_configs

    root = Path(project_root).resolve()
    return PackageToolExpander(
        catalogs=load_project_package_catalogs(root),
        configs_by_id=load_project_package_configs(root, packages),
    )


__all__ = [
    "ExpandResult",
    "PackageToolExpander",
    "bare_package_tool_spec_error",
    "build_package_expander",
    "is_package_wildcard_spec",
    "package_spec_error",
    "parse_package_tool_name",
]
