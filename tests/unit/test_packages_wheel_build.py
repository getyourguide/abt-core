"""Every tool package under ``packages/`` builds a wheel that carries metadata only.

abt reads a package's ``tools/`` from the filesystem (``abt deps``), so shipping it in the wheel would add a
top-level ``tools`` package that every tool package would write into the same site-packages directory.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

PACKAGES_DIR = Path(__file__).resolve().parents[2] / "packages"
PACKAGE_DIRS = sorted(p for p in PACKAGES_DIR.iterdir() if (p / "pyproject.toml").is_file())

BUILD_TIMEOUT_SECONDS = 180
# Fetching the build backend needs the package index; these uv messages mean it was unreachable, not that the
# package is misconfigured.
NETWORK_ERROR_MARKERS = ("Failed to fetch", "error sending request", "dns error", "tcp connect error", "timed out")
# These make uv build in the current environment or without the index, which the documented
# `cd packages/<name> && uv build` does not.
RESOLUTION_OVERRIDES = (
    "VIRTUAL_ENV",
    "UV_NO_BUILD_ISOLATION",
    "UV_NO_BUILD_ISOLATION_PACKAGE",
    "UV_OFFLINE",
    "UV_NO_INDEX",
)

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required to build wheels")


@pytest.mark.parametrize("package_dir", PACKAGE_DIRS, ids=lambda p: p.name)
def test_package_builds_metadata_only_wheel(package_dir: Path, tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in RESOLUTION_OVERRIDES}
    try:
        result = subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(tmp_path)],
            cwd=package_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=BUILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        pytest.skip(f"uv build exceeded {BUILD_TIMEOUT_SECONDS}s: network problem, not a packaging regression")
    if result.returncode != 0 and any(marker in result.stderr for marker in NETWORK_ERROR_MARKERS):
        pytest.skip(f"package index unreachable: network problem, not a packaging regression\n{result.stderr}")
    assert result.returncode == 0, result.stderr

    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
    dist_info = f"{wheel.name.rsplit('-', 3)[0]}.dist-info"
    assert {f"{dist_info}/METADATA", f"{dist_info}/WHEEL"} <= set(names), names
    assert {name.split("/", 1)[0] for name in names} == {dist_info}, names
