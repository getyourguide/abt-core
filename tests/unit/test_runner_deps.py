"""Tests for AbtRunner.invoke(['deps']) -- SDK integration for abt deps."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from abt.runner import AbtRunner, AbtRunnerResult
from abt.runner.cli_args import parse_runner_cli_args

pytestmark = pytest.mark.usefixtures("abt_project_dirs")

# ---------------------------------------------------------------------------
# cli_args: deps command parsing
# ---------------------------------------------------------------------------


def test_parse_deps_command() -> None:
    opts = parse_runner_cli_args(["deps"], {})
    assert opts.command == "deps"
    assert opts.clean is False
    assert opts.upgrade is False


def test_parse_deps_clean_flag() -> None:
    opts = parse_runner_cli_args(["deps", "--clean"], {})
    assert opts.clean is True


def test_parse_deps_clean_kwarg() -> None:
    opts = parse_runner_cli_args(["deps"], {"clean": True})
    assert opts.clean is True


def test_clean_rejected_for_other_commands() -> None:
    with pytest.raises(ValueError, match="--clean is only supported for 'deps'"):
        parse_runner_cli_args(["run", "-s", "x"], {"clean": True})


def test_parse_deps_upgrade_flag() -> None:
    opts = parse_runner_cli_args(["deps", "--upgrade"], {})
    assert opts.upgrade is True


def test_parse_deps_upgrade_kwarg() -> None:
    opts = parse_runner_cli_args(["deps"], {"upgrade": True})
    assert opts.upgrade is True


def test_upgrade_rejected_for_other_commands() -> None:
    with pytest.raises(ValueError, match="--upgrade is only supported for 'deps'"):
        parse_runner_cli_args(["run", "-s", "x"], {"upgrade": True})


# ---------------------------------------------------------------------------
# AbtRunner.invoke(["deps"]) -- success path
# ---------------------------------------------------------------------------


def test_runner_invoke_deps_success(tmp_path: Path) -> None:
    installed = [tmp_path / ".abt_packages" / "mypkg"]

    with patch("abt.runner.core.install_declared_packages", return_value=installed) as mock_install:
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps"])

    assert isinstance(result, AbtRunnerResult)
    assert result.success is True
    assert result.result == installed
    assert result.exception is None
    mock_install.assert_called_once_with(tmp_path.resolve(), clean=False, upgrade=False)


def test_runner_invoke_deps_clean(tmp_path: Path) -> None:
    with patch("abt.runner.core.install_declared_packages", return_value=[]) as mock_install:
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps", "--clean"])

    assert result.success is True
    mock_install.assert_called_once_with(tmp_path.resolve(), clean=True, upgrade=False)


def test_runner_invoke_deps_clean_via_kwarg(tmp_path: Path) -> None:
    with patch("abt.runner.core.install_declared_packages", return_value=[]) as mock_install:
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps"], clean=True)

    assert result.success is True
    mock_install.assert_called_once_with(tmp_path.resolve(), clean=True, upgrade=False)


def test_runner_invoke_deps_upgrade(tmp_path: Path) -> None:
    with patch("abt.runner.core.install_declared_packages", return_value=[]) as mock_install:
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps", "--upgrade"])

    assert result.success is True
    mock_install.assert_called_once_with(tmp_path.resolve(), clean=False, upgrade=True)


# ---------------------------------------------------------------------------
# AbtRunner.invoke(["deps"]) -- error paths
# ---------------------------------------------------------------------------


def test_runner_invoke_deps_not_implemented(tmp_path: Path) -> None:
    with patch(
        "abt.runner.core.install_declared_packages",
        side_effect=NotImplementedError("PyPI not supported"),
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps"])

    assert result.success is False
    assert isinstance(result.exception, NotImplementedError)


def test_runner_invoke_deps_os_error(tmp_path: Path) -> None:
    with patch(
        "abt.runner.core.install_declared_packages",
        side_effect=OSError("disk full"),
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps"])

    assert result.success is False
    assert isinstance(result.exception, OSError)


def test_runner_invoke_deps_value_error(tmp_path: Path) -> None:
    with patch(
        "abt.runner.core.install_declared_packages",
        side_effect=ValueError("bad spec"),
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        result = runner.invoke(["deps"])

    assert result.success is False
    assert isinstance(result.exception, ValueError)


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------


def test_runner_deps_emits_callbacks(tmp_path: Path) -> None:
    events: list[tuple[str, object]] = []

    def cb(phase: str, data: object) -> None:
        events.append((phase, data))

    with patch("abt.runner.core.install_declared_packages", return_value=[]):
        runner = AbtRunner(project_root=str(tmp_path), callbacks=[cb])
        runner.invoke(["deps"])

    phases = [e[0] for e in events]
    assert "before:deps" in phases
    assert "after:deps" in phases


def test_runner_deps_after_callback_receives_paths(tmp_path: Path) -> None:
    """after:deps callback data is the installed paths list, not None."""
    installed = [tmp_path / ".abt_packages" / "mypkg"]
    received: list[object] = []

    def cb(phase: str, data: object) -> None:
        if phase == "after:deps":
            received.append(data)

    with patch("abt.runner.core.install_declared_packages", return_value=installed):
        runner = AbtRunner(project_root=str(tmp_path), callbacks=[cb])
        runner.invoke(["deps"])

    assert len(received) == 1
    assert received[0] == installed


async def test_runner_ainvoke_deps(tmp_path: Path) -> None:
    """ainvoke(["deps"]) works from an async context."""
    installed = [tmp_path / ".abt_packages" / "mypkg"]
    with patch("abt.runner.core.install_declared_packages", return_value=installed):
        runner = AbtRunner(project_root=str(tmp_path))
        result = await runner.ainvoke(["deps"])

    assert result.success is True
    assert result.result == installed


async def test_runner_ainvoke_deps_error(tmp_path: Path) -> None:
    """ainvoke captures errors the same way invoke does."""
    with patch(
        "abt.runner.core.install_declared_packages",
        side_effect=OSError("disk full"),
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        result = await runner.ainvoke(["deps"])

    assert result.success is False
    assert isinstance(result.exception, OSError)
