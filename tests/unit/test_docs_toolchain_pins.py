"""The docs toolchain must stay on MkDocs 1.x.

MkDocs 2.0 removes the plugin system and rewrites theming, which the docs site depends on.
Without an upper bound, a fresh lock resolves to 2.x as soon as a stable release ships.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_docs_group_caps_mkdocs_below_2() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(spec) for spec in pyproject["dependency-groups"]["docs"]]
    mkdocs = [req for req in requirements if req.name == "mkdocs"]

    assert len(mkdocs) == 1, "docs group must declare mkdocs exactly once"
    assert mkdocs[0].specifier.contains("1.6.1")
    # Probe several 2.x versions: a bare `!=2.0.0` exclusion would still let 2.1.0 resolve.
    for version in ("2.0.0", "2.0.1", "2.1.0", "2.9.9", "3.0.0"):
        assert not mkdocs[0].specifier.contains(version), version
