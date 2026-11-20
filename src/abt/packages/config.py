"""Project ``config.packages`` parsing and effective policy resolution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from abt.packages.catalog import PackageCatalog


@dataclass(frozen=True, slots=True)
class ComponentPackageConfig:
    enabled: bool | None = None
    allow_writes: bool | None = None


@dataclass(frozen=True, slots=True)
class PackageLimits:
    request_timeout_seconds: float = 30.0


@dataclass(frozen=True, slots=True)
class PackageProjectConfig:
    enabled: bool = True
    allow_writes: bool | None = None
    disabled_components: tuple[str, ...] = ()
    components: dict[str, ComponentPackageConfig] = field(default_factory=dict)
    limits: PackageLimits = field(default_factory=PackageLimits)


def _coerce_bool(raw: Any) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("false", "0", "no", "off", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
    if isinstance(raw, (int, float)):
        return raw != 0
    return bool(raw)


def _parse_limits(raw: Any) -> PackageLimits:
    if not isinstance(raw, dict):
        return PackageLimits()
    timeout_raw = raw.get("request_timeout_seconds", 30)
    try:
        timeout = float(timeout_raw)
    except (TypeError, ValueError):
        timeout = 30.0
    return PackageLimits(request_timeout_seconds=max(0.1, timeout))


def _parse_component_config(raw: Any) -> ComponentPackageConfig:
    if not isinstance(raw, dict):
        return ComponentPackageConfig()
    return ComponentPackageConfig(
        enabled=_coerce_bool(raw.get("enabled")),
        allow_writes=_coerce_bool(raw.get("allow_writes")),
    )


def _parse_component_name_list(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(x).strip() for x in raw if str(x).strip())


def package_project_config_from_dict(raw: dict[str, Any] | None) -> PackageProjectConfig:
    if not isinstance(raw, dict):
        return PackageProjectConfig()
    enabled = _coerce_bool(raw.get("enabled"))
    components_raw = raw.get("components")
    components: dict[str, ComponentPackageConfig] = {}
    if isinstance(components_raw, dict):
        for name, comp_raw in components_raw.items():
            key = str(name).strip()
            if key:
                components[key] = _parse_component_config(comp_raw)
    return PackageProjectConfig(
        enabled=enabled is not False,
        allow_writes=_coerce_bool(raw.get("allow_writes")),
        disabled_components=_parse_component_name_list(raw.get("disabled_components")),
        components=components,
        limits=_parse_limits(raw.get("limits")),
    )


def load_project_package_configs(
    project_root: Any, packages: Mapping[str, Any] | None
) -> dict[str, PackageProjectConfig]:
    """Return merged ``config.packages`` keyed by package id (manifest ``name``).

    *packages* is the compiled ``ProjectConfig.packages`` (``manifest.project_config`` at
    run time) — never re-read from ``abt.yaml``. Packages installed from
    ``abt_packages.yml`` are enabled with safe defaults even when omitted from
    ``abt.yaml``. Explicit ``config.packages`` entries override those defaults.
    """
    from pathlib import Path

    from abt.packages.catalog import load_package_catalog
    from abt.packages.discovery import installed_package_roots

    root = Path(project_root).resolve()
    out: dict[str, PackageProjectConfig] = {}
    shorthand_to_id: dict[str, str] = {}
    for package_root in installed_package_roots(root):
        catalog = load_package_catalog(package_root)
        if catalog is None:
            continue
        out[catalog.package_id] = PackageProjectConfig()
        shorthand_to_id[catalog.shorthand] = catalog.package_id

    if packages:
        for package_id, cfg_raw in packages.items():
            key = str(package_id).strip()
            if not key:
                continue
            resolved_key = shorthand_to_id.get(key, key)
            if isinstance(cfg_raw, dict):
                out[resolved_key] = package_project_config_from_dict(cfg_raw)
            else:
                out[resolved_key] = PackageProjectConfig()
    return out


def resolve_package_project_config(
    catalog: PackageCatalog,
    configs_by_id: dict[str, PackageProjectConfig],
) -> PackageProjectConfig:
    """Resolve project config for *catalog* by id, then shorthand fallback."""
    if catalog.package_id in configs_by_id:
        return configs_by_id[catalog.package_id]
    if catalog.shorthand in configs_by_id:
        return configs_by_id[catalog.shorthand]
    return PackageProjectConfig()


def is_component_enabled(
    catalog: PackageCatalog,
    pkg_cfg: PackageProjectConfig,
    component: str,
) -> bool:
    if component not in catalog.components:
        return False
    comp_cfg = pkg_cfg.components.get(component)
    if comp_cfg is not None and comp_cfg.enabled is False:
        return False
    return component not in pkg_cfg.disabled_components


def package_allow_writes(pkg_cfg: PackageProjectConfig, _catalog: PackageCatalog) -> bool:
    if pkg_cfg.allow_writes is not None:
        return pkg_cfg.allow_writes
    return False


def component_allow_writes(
    catalog: PackageCatalog,
    pkg_cfg: PackageProjectConfig,
    component: str,
) -> bool:
    comp_cfg = pkg_cfg.components.get(component)
    if comp_cfg is not None and comp_cfg.allow_writes is not None:
        return comp_cfg.allow_writes
    return package_allow_writes(pkg_cfg, catalog)


def effective_allow_writes_for_component(
    catalog: PackageCatalog,
    pkg_cfg: PackageProjectConfig,
    component: str,
) -> bool:
    return component_allow_writes(catalog, pkg_cfg, component)


def merged_package_config_view(
    catalog: PackageCatalog,
    pkg_cfg: PackageProjectConfig,
) -> dict[str, Any]:
    """Human-readable merged config for ``abt config show``."""
    return {
        "package_id": catalog.package_id,
        "shorthand": catalog.shorthand,
        "enabled": pkg_cfg.enabled,
        "allow_writes": package_allow_writes(pkg_cfg, catalog),
        "disabled_components": list(pkg_cfg.disabled_components),
        "components": {
            name: {
                "enabled": is_component_enabled(catalog, pkg_cfg, name),
                "allow_writes": effective_allow_writes_for_component(catalog, pkg_cfg, name),
            }
            for name in catalog.components
        },
        "limits": {
            "request_timeout_seconds": pkg_cfg.limits.request_timeout_seconds,
        },
    }


__all__ = [
    "ComponentPackageConfig",
    "PackageLimits",
    "PackageProjectConfig",
    "component_allow_writes",
    "effective_allow_writes_for_component",
    "is_component_enabled",
    "load_project_package_configs",
    "merged_package_config_view",
    "package_allow_writes",
    "package_project_config_from_dict",
    "resolve_package_project_config",
]
