"""Package manifest catalog — typed view of ``abt_package.yaml``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from abt.packages.discovery import installed_package_roots
from abt.packages.spec import load_package_manifest, package_python_id

ToolAccess = Literal["read", "write"]


@dataclass(frozen=True, slots=True)
class ToolCatalogEntry:
    name: str
    access: ToolAccess
    sdk: str | None = None
    component: str = ""


@dataclass(frozen=True, slots=True)
class ComponentCatalogEntry:
    name: str
    description: str
    access: ToolAccess
    tools: tuple[ToolCatalogEntry, ...]


@dataclass(frozen=True, slots=True)
class PackageDefaults:
    allow_writes: bool = False


@dataclass(frozen=True, slots=True)
class PackageCatalog:
    package_id: str
    shorthand: str
    package_root: Path
    description: str
    defaults: PackageDefaults
    components: dict[str, ComponentCatalogEntry]
    requires_abt_core: str | None = None

    def tool_by_name(self, name: str) -> ToolCatalogEntry | None:
        for comp in self.components.values():
            for tool in comp.tools:
                if tool.name == name:
                    return tool
        return None

    def iter_tools(
        self,
        *,
        components: frozenset[str] | None = None,
        access: ToolAccess | None = None,
    ) -> tuple[ToolCatalogEntry, ...]:
        out: list[ToolCatalogEntry] = []
        for comp_name, comp in self.components.items():
            if components is not None and comp_name not in components:
                continue
            for tool in comp.tools:
                if access is not None and tool.access != access:
                    continue
                out.append(tool)
        return tuple(out)


def _coerce_access(raw: Any, *, default: ToolAccess = "read") -> ToolAccess:
    s = str(raw or default).strip().lower()
    if s == "write":
        return "write"
    return "read"


def _parse_tool_entry(raw: Any, *, component: str) -> ToolCatalogEntry | None:
    if isinstance(raw, str):
        name = raw.strip()
        if not name:
            return None
        return ToolCatalogEntry(name=name, access="read", component=component)
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    access = _coerce_access(raw.get("access"))
    sdk_raw = raw.get("sdk")
    sdk = str(sdk_raw).strip() if sdk_raw not in (None, "") else None
    return ToolCatalogEntry(name=name, access=access, sdk=sdk, component=component)


def catalog_from_manifest(package_root: Path, manifest: dict[str, Any]) -> PackageCatalog | None:
    package_id = str(manifest.get("name") or package_root.name).strip()
    if not package_id:
        return None
    shorthand = str(manifest.get("shorthand") or package_python_id(package_id)).strip()
    description = str(manifest.get("description") or "").strip()
    defaults_raw = manifest.get("defaults") if isinstance(manifest.get("defaults"), dict) else {}
    defaults = PackageDefaults(allow_writes=bool(defaults_raw.get("allow_writes", False)))

    components: dict[str, ComponentCatalogEntry] = {}
    raw_components = manifest.get("components")
    if isinstance(raw_components, dict):
        for comp_name, comp_raw in raw_components.items():
            comp_key = str(comp_name).strip()
            if not comp_key or not isinstance(comp_raw, dict):
                continue
            tools_raw = comp_raw.get("tools")
            tool_entries: list[ToolCatalogEntry] = []
            if isinstance(tools_raw, list):
                for item in tools_raw:
                    entry = _parse_tool_entry(item, component=comp_key)
                    if entry is not None:
                        tool_entries.append(entry)
            components[comp_key] = ComponentCatalogEntry(
                name=comp_key,
                description=str(comp_raw.get("description") or "").strip(),
                access=_coerce_access(comp_raw.get("access")),
                tools=tuple(tool_entries),
            )

    requires_abt_core = str(manifest.get("requires-abt-core") or "").strip() or None

    return PackageCatalog(
        package_id=package_id,
        shorthand=shorthand,
        package_root=package_root,
        description=description,
        defaults=defaults,
        components=components,
        requires_abt_core=requires_abt_core,
    )


def load_package_catalog(package_root: Path) -> PackageCatalog | None:
    manifest = load_package_manifest(package_root)
    if not manifest:
        return None
    return catalog_from_manifest(package_root, manifest)


def load_project_package_catalogs(project_root: Path) -> dict[str, PackageCatalog]:
    """Map package shorthand → catalog for installed packages."""
    out: dict[str, PackageCatalog] = {}
    for pr in installed_package_roots(project_root):
        catalog = load_package_catalog(pr)
        if catalog is None:
            continue
        out[catalog.shorthand] = catalog
    return out


__all__ = [
    "ComponentCatalogEntry",
    "PackageCatalog",
    "PackageDefaults",
    "ToolAccess",
    "ToolCatalogEntry",
    "catalog_from_manifest",
    "load_package_catalog",
    "load_project_package_catalogs",
]
