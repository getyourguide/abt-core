"""Unit tests for compile-time package tool validation."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts.compile import compile_manifest
from abt.artifacts.discovery import AgentDiscovery
from abt.packages.errors import IncompatibleAbtCoreVersion, InvalidPackageToolSpec, PackageWriteViolation
from abt.packages.validation import validate_agent_package_tool_specs

REPO_ROOT = Path(__file__).resolve().parents[2]


def _link_packages(project_root: Path) -> None:
    dest_root = project_root / ".abt_packages"
    dest_root.mkdir(parents=True, exist_ok=True)
    for pkg in ("abt-git-tools", "abt-gh-tools"):
        dest = dest_root / pkg
        if not dest.exists():
            dest.symlink_to(REPO_ROOT / "packages" / pkg, target_is_directory=True)


def _write_agent(tmp_path: Path, name: str, *, tools: list[str]) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(exist_ok=True)
    tools_yaml = "\n".join(f"  - {t}" for t in tools)
    (agents / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: test agent\ntools:\n{tools_yaml}\n---\n\nBody.\n",
        encoding="utf-8",
    )


def test_validate_agent_package_tool_specs_raises_on_unknown_spec(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "bundled", tools=["git__investigation"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    with pytest.raises(InvalidPackageToolSpec, match="git__investigation"):
        validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_invalid_spec_error_names_double_underscore_syntax(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "unknown", tools=["git__nonexistent"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    with pytest.raises(InvalidPackageToolSpec, match=r"Use provider__tool_name or provider__\*"):
        validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_validate_agent_package_tool_specs_rejects_git_read_group(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "read", tools=["git__read"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    with pytest.raises(InvalidPackageToolSpec, match="git__read"):
        validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_validate_agent_package_tool_specs_allows_wildcard_without_writes(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "wildcard", tools=["git__*"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_validate_agent_package_tool_specs_raises_on_blocked_write(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "blocked", tools=["git__git_push"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    with pytest.raises(PackageWriteViolation, match="git__git_push"):
        validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_validate_agent_package_tool_specs_rejects_bare_package_tool_name(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "blocked", tools=["git_push"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    with pytest.raises(InvalidPackageToolSpec, match="git__git_push"):
        validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_compile_manifest_fails_on_unknown_spec(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "bundled", tools=["git__investigation"])
    with pytest.raises(InvalidPackageToolSpec, match="Unknown package tool"):
        compile_manifest(tmp_path, live=True)


def test_compile_manifest_fails_on_blocked_package_write_spec(tmp_path: Path) -> None:
    _link_packages(tmp_path)
    _write_agent(tmp_path, "blocked", tools=["git__git_push"])
    with pytest.raises(PackageWriteViolation, match="git__git_push"):
        compile_manifest(tmp_path, live=True)


def _install_incompatible_package(tmp_path: Path) -> None:
    pkg_dir = tmp_path / ".abt_packages" / "demo-tools"
    pkg_dir.mkdir(parents=True)
    manifest = {
        "name": "demo-tools",
        "shorthand": "demo",
        "requires-abt-core": ">=99.0,<100.0",
        "components": {
            "search": {"description": "search", "tools": [{"name": "lookup", "access": "read"}]},
        },
    }
    (pkg_dir / "abt_package.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")


def test_validate_agent_package_tool_specs_raises_on_incompatible_abt_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("abt.packages.validation.installed_abt_core_version", lambda: "0.11.2")
    _install_incompatible_package(tmp_path)
    _write_agent(tmp_path, "demo_agent", tools=["demo__lookup"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    with pytest.raises(IncompatibleAbtCoreVersion, match="demo-tools"):
        validate_agent_package_tool_specs(tmp_path, nodes, packages=None)


def test_validate_agent_package_tool_specs_ok_when_abt_core_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("abt.packages.validation.installed_abt_core_version", lambda: "99.5.0")
    _install_incompatible_package(tmp_path)
    _write_agent(tmp_path, "demo_agent", tools=["demo__lookup"])
    nodes = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path).discover()
    validate_agent_package_tool_specs(tmp_path, nodes, packages=None)
