"""Unit tests for shared run command helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import stub_manifest

from abt.commands.run import run_project
from abt.core.orchestrator import RunResult
from abt.selector import SelectedAgent


@pytest.mark.asyncio
async def test_run_project_builds_tool_when_factory_omitted(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    selected = SelectedAgent(name="a")
    expected = RunResult(ok=True, text="ok")
    fake_instance = MagicMock()
    fake_instance.run_by_name = AsyncMock(return_value=expected)

    with patch("abt.commands.run.AgentBuildTool", return_value=fake_instance) as ctor:
        result = await run_project(
            selected,
            "hello",
            None,
            Path(tmp_path),
            manifest=manifest,
        )

    assert result is expected
    ctor.assert_called_once()
    call_kw = ctor.call_args.kwargs
    assert call_kw["profiles_dir"] is None
    assert call_kw["publish_profile_env"] is True


@pytest.mark.asyncio
async def test_run_project_passes_publish_profile_env_override_to_factory(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    selected = SelectedAgent(name="a")
    expected = RunResult(ok=True, text="ok")
    fake_instance = MagicMock()
    fake_instance.run_by_name = AsyncMock(return_value=expected)

    with patch("abt.commands.run.AgentBuildTool", return_value=fake_instance) as ctor:
        result = await run_project(
            selected,
            "hello",
            None,
            Path(tmp_path),
            manifest=manifest,
            publish_profile_env=False,
        )

    assert result is expected
    assert ctor.call_args.kwargs["publish_profile_env"] is False


@pytest.mark.asyncio
async def test_run_project_sets_run_results_dir_from_workspace(tmp_path: Path) -> None:
    manifest = stub_manifest(["c"])
    selected = SelectedAgent(name="c")
    fake_instance = MagicMock()
    fake_instance.run_by_name = AsyncMock(return_value=RunResult(ok=True, text="x"))
    ws = tmp_path / "ws"
    ws.mkdir()
    await run_project(
        selected,
        "p",
        None,
        Path(tmp_path),
        manifest=manifest,
        factory=fake_instance,
        workspace=str(ws),
    )
    rrd = fake_instance.run_by_name.await_args.kwargs["run_results_dir"]
    assert rrd == ws.resolve() / "target" / "run_results"


@pytest.mark.asyncio
async def test_run_project_uses_injected_factory_without_reinitializing(tmp_path: Path) -> None:
    """Passing ``factory`` skips ``AgentBuildTool`` construction in ``run_project``."""
    manifest = stub_manifest(["a"])
    selected = SelectedAgent(name="a")
    expected = RunResult(ok=True, text="ok")
    fake_factory = MagicMock()
    fake_factory.run_by_name = AsyncMock(return_value=expected)

    with patch("abt.commands.run.AgentBuildTool") as ctor:
        result = await run_project(
            selected,
            "hello",
            None,
            Path(tmp_path),
            manifest=manifest,
            factory=fake_factory,
        )

    assert result is expected
    ctor.assert_not_called()
    fake_factory.run_by_name.assert_awaited_once()
