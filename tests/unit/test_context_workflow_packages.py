"""Regression tests for package context discovery (parallel merge)."""

from __future__ import annotations

from pathlib import Path

from abt.artifacts.context_workflow import _discover_package_context_files


def test_discover_package_context_files_two_packages_merges_all(tmp_path: Path) -> None:
    """Multi-package branch must merge each root's map (Future-keying bug caused KeyError)."""
    base = tmp_path / ".abt_packages"
    for dirname, pkg in [("alpha", "alpha_pkg"), ("beta", "beta_pkg")]:
        p = base / dirname
        p.mkdir(parents=True)
        (p / "abt_package.yaml").write_text(f"name: {pkg}\n", encoding="utf-8")
        ctx = p / "context" / "foo"
        ctx.mkdir(parents=True)
        (ctx / "bar.md").write_text(f"from {pkg}", encoding="utf-8")
    out = _discover_package_context_files(tmp_path)
    assert out["alpha_pkg.foo/bar"] == "from alpha_pkg"
    assert out["beta_pkg.foo/bar"] == "from beta_pkg"
