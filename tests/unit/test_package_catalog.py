"""Unit tests for package catalog parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.infra.module_loader import load_package_tools_module
from abt.packages.catalog import catalog_from_manifest, load_package_catalog


def test_catalog_from_manifest_databricks_components() -> None:
    manifest = {
        "name": "abt-databricks-tools",
        "shorthand": "databricks",
        "defaults": {"allow_writes": False},
        "components": {
            "jobs": {
                "description": "jobs",
                "tools": [
                    {"name": "run_get", "access": "read", "sdk": "jobs.get_run"},
                    {"name": "job_cancel", "access": "write"},
                ],
            }
        },
    }
    catalog = catalog_from_manifest(Path("/tmp/pkg"), manifest)
    assert catalog is not None
    assert catalog.shorthand == "databricks"
    assert catalog.defaults.allow_writes is False
    jobs = catalog.components["jobs"]
    assert len(jobs.tools) == 2
    assert jobs.tools[1].access == "write"


def test_load_package_catalog_from_repo_package() -> None:
    root = Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools"
    catalog = load_package_catalog(root)
    assert catalog is not None
    assert catalog.shorthand == "git"
    assert "clone" in catalog.components
    assert "workspace" in catalog.components
    assert "write" in catalog.components
    clone_names = {t.name for t in catalog.components["clone"].tools}
    workspace_names = {t.name for t in catalog.components["workspace"].tools}
    assert clone_names == {"git_clone"}
    assert "git_log" in workspace_names
    assert "git_repo_search" in workspace_names
    assert catalog.requires_abt_core == ">=0.0.1,<1.0.0"


def test_catalog_from_manifest_requires_abt_core_defaults_to_none() -> None:
    manifest = {"name": "no-constraint", "shorthand": "nc"}
    catalog = catalog_from_manifest(Path("/tmp/pkg"), manifest)
    assert catalog is not None
    assert catalog.requires_abt_core is None


def test_catalog_from_manifest_parses_requires_abt_core() -> None:
    manifest = {"name": "constrained", "shorthand": "cs", "requires-abt-core": ">=0.11,<1.0.0"}
    catalog = catalog_from_manifest(Path("/tmp/pkg"), manifest)
    assert catalog is not None
    assert catalog.requires_abt_core == ">=0.11,<1.0.0"


def _all_package_roots() -> list[Path]:
    """All in-repo packages that ship an ``abt_package.yaml`` catalog."""
    repo_root = Path(__file__).resolve().parents[2]
    return sorted((p.parent for p in (repo_root / "packages").glob("*/abt_package.yaml")), key=lambda p: p.name)


@pytest.mark.parametrize("package_root", _all_package_roots(), ids=lambda p: p.name)
def test_catalog_tools_are_exported_from_tools_init(package_root: Path) -> None:
    """Every tool listed in abt_package.yaml must actually be importable from tools/__init__.py.

    Runtime tool discovery (``discover_tools`` in ``abt.runtime.base``) scans
    ``vars()`` of the loaded ``tools/__init__.py`` module for ``BaseTool``
    instances and keys them by ``attr.name`` — it does not scan submodules,
    consult ``__all__``, or key off the module variable name. A catalog
    entry with no matching ``BaseTool.name`` is silently invisible at runtime
    even though ``abt compile`` and unit tests may not notice.
    """
    catalog = load_package_catalog(package_root)
    assert catalog is not None, f"No catalog manifest for {package_root}"

    tools_dir = package_root / "tools"
    assert tools_dir.is_dir(), f"{package_root.name} has no tools/ directory"

    from langchain_core.tools import BaseTool

    mod = load_package_tools_module(tools_dir)
    exported = {
        attr.name
        for attr in vars(mod).values()
        if isinstance(attr, BaseTool) and isinstance(attr.name, str) and attr.name.strip()
    }

    catalog_tool_names = {t.name for t in catalog.iter_tools()}
    missing = catalog_tool_names - exported
    assert not missing, (
        f"{package_root.name}: abt_package.yaml lists tool(s) not exported from tools/__init__.py: {sorted(missing)}"
    )
