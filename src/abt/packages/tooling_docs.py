"""Package tooling introspection for ``abt config show`` and ``abt docs package``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from abt.packages.catalog import PackageCatalog, load_project_package_catalogs
from abt.packages.config import (
    load_project_package_configs,
    merged_package_config_view,
    resolve_package_project_config,
)
from abt.packages.expander import build_package_expander
from abt.runtime.agent_node import AgentNode


@dataclass(frozen=True, slots=True)
class PackageToolingLine:
    key: str
    value: Any
    source: str


def format_package_catalog(catalog: PackageCatalog) -> str:
    lines: list[str] = [
        f"Package: {catalog.package_id} ({catalog.shorthand})",
        catalog.description,
        "",
    ]
    for comp_name, comp in sorted(catalog.components.items()):
        lines.append(f"  [{comp_name}] {comp.description or comp_name}")
        for tool in comp.tools:
            sdk = f" → {tool.sdk}" if tool.sdk else ""
            lines.append(f"    - {tool.name} ({tool.access}){sdk}")
    return "\n".join(lines)


def resolve_agent_package_tooling_lines(
    node: AgentNode,
    *,
    project_root: Path,
    packages: Mapping[str, Any] | None,
) -> list[PackageToolingLine]:
    expander = build_package_expander(project_root, packages)
    configs = load_project_package_configs(project_root, packages)
    catalogs = load_project_package_catalogs(project_root)
    lines: list[PackageToolingLine] = []

    package_specs = [s for s in (node.tools or []) if "__" in s and s.split("__", 1)[0] in catalogs]
    if not package_specs:
        return lines

    expanded = expander.expand_specs(package_specs)
    lines.append(
        PackageToolingLine(
            key="package_tools.resolved",
            value=expanded.registry_tools,
            source="ToolingResolver / PackageToolExpander",
        )
    )
    if expanded.blocked_write_specs:
        lines.append(
            PackageToolingLine(
                key="package_tools.blocked_writes",
                value=expanded.blocked_write_specs,
                source="config.packages allow_writes",
            )
        )

    seen_packages: set[str] = set()
    for spec in package_specs:
        shorthand = spec.split("__", 1)[0]
        catalog = catalogs.get(shorthand)
        if catalog is None or catalog.package_id in seen_packages:
            continue
        seen_packages.add(catalog.package_id)
        pkg_cfg = resolve_package_project_config(catalog, configs)
        merged = merged_package_config_view(catalog, pkg_cfg)
        lines.append(
            PackageToolingLine(
                key=f"config.packages.{catalog.package_id}",
                value=merged,
                source="abt.yaml config.packages + installed package defaults",
            )
        )
    return lines


def format_package_tooling_lines(lines: list[PackageToolingLine]) -> str:
    if not lines:
        return ""
    rendered: list[str] = ["", "Package tooling:"]
    for line in lines:
        rendered.append(f"  {line.key}: {line.value!r}  ({line.source})")
    return "\n".join(rendered)


def resolve_package_docs(project_root: Path, shorthand: str) -> str:
    catalogs = load_project_package_catalogs(project_root)
    catalog = catalogs.get(shorthand.strip())
    if catalog is None:
        known = ", ".join(sorted(catalogs)) or "(none)"
        raise ValueError(f"Unknown package shorthand {shorthand!r}. Installed: {known}")
    return format_package_catalog(catalog)


__all__ = [
    "PackageToolingLine",
    "format_package_catalog",
    "format_package_tooling_lines",
    "resolve_agent_package_tooling_lines",
    "resolve_package_docs",
]
