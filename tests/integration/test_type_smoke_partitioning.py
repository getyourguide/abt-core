"""Config partitioning: a ``deepagent``-mode node's ``activates:`` still become ``subagents``."""

from __future__ import annotations

import pytest


@pytest.mark.integration
def test_deepagent_mode_with_depth_produces_subagent(
    _patch_runtime_deps, type_smoke_root, build_type_smoke_config
) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "stg-with-source")
    assert [sa["name"] for sa in cfg.subagents] == ["source-mc"]


@pytest.mark.integration
def test_deepagent_mode_multiple_deps_are_subagents(
    _patch_runtime_deps, type_smoke_root, build_type_smoke_config
) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "stg-mixed")
    names = sorted(sa["name"] for sa in cfg.subagents)
    assert names == ["model-leaf", "source-mc"]
