"""Tests for :func:`abt.bootstrap.bootstrap_project` dry-run env handling."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from abt.bootstrap import bootstrap_project


@pytest.fixture
def hello_world_root() -> Path:
    return Path(__file__).resolve().parents[2] / "examples" / "hello-world"


def test_bootstrap_dry_run_restores_prior_abt_mock_external_context(
    hello_world_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ABT_MOCK_EXTERNAL_CONTEXT`` is only forced during compile, then restored."""
    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "0")
    root = str(hello_world_root)
    with bootstrap_project(
        project_root=root,
        workspace=None,
        target=None,
        profiles_dir=None,
        dry_run=True,
    ) as bs:
        assert len(bs.manifest.agents) > 0
    assert os.environ.get("ABT_MOCK_EXTERNAL_CONTEXT") == "0"


def test_bootstrap_dry_run_unsets_mock_when_env_was_unset(
    hello_world_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ABT_MOCK_EXTERNAL_CONTEXT", raising=False)
    root = str(hello_world_root)
    with bootstrap_project(
        project_root=root,
        workspace=None,
        target=None,
        profiles_dir=None,
        dry_run=True,
    ) as bs:
        assert bs.manifest is not None
    assert os.environ.get("ABT_MOCK_EXTERNAL_CONTEXT") is None
