"""Every tool package under ``packages/`` ships the repository license and declares it in pyproject."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGES_DIR = REPO_ROOT / "packages"
PACKAGE_DIRS = sorted(p for p in PACKAGES_DIR.iterdir() if (p / "pyproject.toml").is_file())


def test_packages_are_discovered() -> None:
    assert len(PACKAGE_DIRS) == 6


@pytest.mark.parametrize("package_dir", PACKAGE_DIRS, ids=lambda p: p.name)
def test_package_ships_root_license(package_dir: Path) -> None:
    license_file = package_dir / "LICENSE"
    assert license_file.is_file(), f"{package_dir.name} has no LICENSE file"
    assert license_file.read_bytes() == (REPO_ROOT / "LICENSE").read_bytes()


@pytest.mark.parametrize("package_dir", PACKAGE_DIRS, ids=lambda p: p.name)
def test_package_pyproject_declares_license_and_readme(package_dir: Path) -> None:
    project = tomllib.loads((package_dir / "pyproject.toml").read_text())["project"]
    assert project.get("license") == "Apache-2.0"
    assert project.get("license-files") == ["LICENSE"]
    assert project.get("readme") == "README.md"
    assert (package_dir / "README.md").is_file()
