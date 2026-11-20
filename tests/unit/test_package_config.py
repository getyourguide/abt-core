"""Unit tests for ``config.packages`` parsing and policy resolution."""

from __future__ import annotations

from pathlib import Path

from abt.packages.catalog import load_package_catalog
from abt.packages.config import (
    is_component_enabled,
    load_project_package_configs,
    package_allow_writes,
    package_project_config_from_dict,
    resolve_package_project_config,
)


def test_package_enabled_by_default_when_configured() -> None:
    cfg = package_project_config_from_dict({})
    assert cfg.enabled is True


def test_disabled_components_opt_out() -> None:
    cfg = package_project_config_from_dict({"disabled_components": ["admin", "sql"]})
    assert cfg.disabled_components == ("admin", "sql")


def test_allow_writes_defaults_false_without_override() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    catalog = load_package_catalog(repo_root / "packages" / "abt-databricks-tools")
    assert catalog is not None
    cfg = package_project_config_from_dict({})
    assert package_allow_writes(cfg, catalog) is False


def test_allow_writes_true_only_when_explicit() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    catalog = load_package_catalog(repo_root / "packages" / "abt-databricks-tools")
    assert catalog is not None
    cfg = package_project_config_from_dict({"allow_writes": True})
    assert package_allow_writes(cfg, catalog) is True


def test_is_component_enabled_all_by_default() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    catalog = load_package_catalog(repo_root / "packages" / "abt-databricks-tools")
    assert catalog is not None
    cfg = package_project_config_from_dict({})
    for name in catalog.components:
        assert is_component_enabled(catalog, cfg, name) is True


def test_is_component_enabled_respects_disabled_components() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    catalog = load_package_catalog(repo_root / "packages" / "abt-databricks-tools")
    assert catalog is not None
    cfg = package_project_config_from_dict({"disabled_components": ["sql"]})
    assert is_component_enabled(catalog, cfg, "jobs") is True
    assert is_component_enabled(catalog, cfg, "sql") is False


def test_load_project_package_configs_bootstraps_installed_packages(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    pkg_src = repo_root / "packages" / "abt-git-tools"
    install_root = tmp_path / ".abt_packages" / "abt-git-tools"
    install_root.mkdir(parents=True)
    (install_root / "abt_package.yaml").write_text((pkg_src / "abt_package.yaml").read_text(), encoding="utf-8")

    configs = load_project_package_configs(tmp_path, None)
    assert "abt-git-tools" in configs
    assert configs["abt-git-tools"].enabled is True


def test_load_project_package_configs_merges_compiled_overrides(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    pkg_src = repo_root / "packages" / "abt-git-tools"
    install_root = tmp_path / ".abt_packages" / "abt-git-tools"
    install_root.mkdir(parents=True)
    (install_root / "abt_package.yaml").write_text((pkg_src / "abt_package.yaml").read_text(), encoding="utf-8")
    configs = load_project_package_configs(tmp_path, {"abt-git-tools": {"enabled": False}})
    assert configs["abt-git-tools"].enabled is False


def test_load_project_package_configs_accepts_shorthand_keys(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    pkg_src = repo_root / "packages" / "abt-git-tools"
    install_root = tmp_path / ".abt_packages" / "abt-git-tools"
    install_root.mkdir(parents=True)
    (install_root / "abt_package.yaml").write_text((pkg_src / "abt_package.yaml").read_text(), encoding="utf-8")
    configs = load_project_package_configs(tmp_path, {"git": {"components": {"write": {"allow_writes": True}}}})
    assert configs["abt-git-tools"].components["write"].allow_writes is True
    assert "git" not in configs


def test_resolve_package_project_config_uses_installed_defaults(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    pkg_src = repo_root / "packages" / "abt-git-tools"
    install_root = tmp_path / ".abt_packages" / "abt-git-tools"
    install_root.mkdir(parents=True)
    (install_root / "abt_package.yaml").write_text((pkg_src / "abt_package.yaml").read_text(), encoding="utf-8")

    catalog = load_package_catalog(install_root)
    assert catalog is not None
    configs = load_project_package_configs(tmp_path, None)
    cfg = resolve_package_project_config(catalog, configs)
    assert cfg.enabled is True
