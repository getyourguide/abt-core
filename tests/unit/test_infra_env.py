"""Unit tests for ``abt.infra.env.load_dot_env``."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from abt.infra.env import load_dot_env


@pytest.fixture(autouse=True)
def _clean_marker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_DOTENV_TEST_VAR", raising=False)


def test_load_dot_env_sets_unset_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("ABT_DOTENV_TEST_VAR=from_dotenv\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    load_dot_env()

    assert os.environ["ABT_DOTENV_TEST_VAR"] == "from_dotenv"


def test_load_dot_env_does_not_override_real_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("ABT_DOTENV_TEST_VAR=from_dotenv\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ABT_DOTENV_TEST_VAR", "from_real_env")

    load_dot_env()

    assert os.environ["ABT_DOTENV_TEST_VAR"] == "from_real_env"


def test_load_dot_env_no_file_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    load_dot_env()  # must not raise

    assert "ABT_DOTENV_TEST_VAR" not in os.environ


def test_load_dot_env_start_dir_ignores_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK/AbtRunner callers pass their known project root — cwd must not matter."""
    project = tmp_path / "project"
    elsewhere = tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    (project / ".env").write_text("ABT_DOTENV_TEST_VAR=from_project_root\n", encoding="utf-8")
    monkeypatch.chdir(elsewhere)

    load_dot_env(project)

    assert os.environ["ABT_DOTENV_TEST_VAR"] == "from_project_root"


def test_load_dot_env_start_dir_walks_up_to_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nested = tmp_path / "nested" / "deeper"
    nested.mkdir(parents=True)
    (tmp_path / ".env").write_text("ABT_DOTENV_TEST_VAR=from_ancestor\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # irrelevant — start_dir wins over cwd

    load_dot_env(nested)

    assert os.environ["ABT_DOTENV_TEST_VAR"] == "from_ancestor"


def test_load_dot_env_start_dir_no_file_is_noop(tmp_path: Path) -> None:
    load_dot_env(tmp_path)  # must not raise

    assert "ABT_DOTENV_TEST_VAR" not in os.environ
