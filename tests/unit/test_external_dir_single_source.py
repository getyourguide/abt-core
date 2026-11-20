"""``external/`` resolves the same at compile (skills) and runtime (``/external/`` backend)."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_runtime_external_dir_matches_project_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.project import ProjectContext
    from abt.runtime.base import get_external_dir

    (tmp_path / "abt.yaml").write_text("paths:\n  external: vendor\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    monkeypatch.setenv("ABT_EXTERNAL_DIR", "/elsewhere")  # internal readers ignore the env copy
    assert get_external_dir() == ctx.external_dir == (tmp_path / "vendor").absolute()
