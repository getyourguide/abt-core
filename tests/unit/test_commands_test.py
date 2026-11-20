"""Unit tests for shared test command helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import stub_manifest

from abt.commands.test import test_project as run_test_project


@pytest.mark.asyncio
async def test_test_project_builds_factory_with_default_publish_env(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    fake_factory = MagicMock()
    fake_factory.context.tests_dir = tmp_path / "tests"
    fake_factory.context.agents_dir = tmp_path / "agents"

    with (
        patch("abt.commands.test.AgentBuildTool", return_value=fake_factory) as ctor,
        patch("abt.commands.test.load_test_suites", return_value=[]),
        patch("abt.commands.test.load_singular_tests", return_value=[]),
    ):
        out = await run_test_project(tmp_path, manifest=manifest)

    assert out == []
    assert ctor.call_args.kwargs["publish_profile_env"] is True


@pytest.mark.asyncio
async def test_test_project_passes_publish_env_override(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    fake_factory = MagicMock()
    fake_factory.context.tests_dir = tmp_path / "tests"
    fake_factory.context.agents_dir = tmp_path / "agents"
    expected = [MagicMock()]

    with (
        patch("abt.commands.test.AgentBuildTool", return_value=fake_factory) as ctor,
        patch("abt.commands.test.load_test_suites", return_value=[MagicMock()]),
        patch("abt.commands.test.load_singular_tests", return_value=[]),
        patch("abt.commands.test.run_all_suites", new_callable=AsyncMock, return_value=expected),
        patch("abt.commands.test.run_singular_tests", new_callable=AsyncMock, return_value=[]),
    ):
        out = await run_test_project(
            tmp_path,
            manifest=manifest,
            publish_profile_env=False,
        )

    assert out == expected
    assert ctor.call_args.kwargs["publish_profile_env"] is False


@pytest.mark.asyncio
async def test_test_project_passes_test_name_to_loaders(tmp_path: Path) -> None:
    manifest = stub_manifest(["a"])
    fake_factory = MagicMock()
    fake_factory.context.tests_dir = tmp_path / "tests"
    fake_factory.context.agents_dir = tmp_path / "agents"

    with (
        patch("abt.commands.test.AgentBuildTool", return_value=fake_factory),
        patch("abt.commands.test.load_test_suites", return_value=[]) as load_suites,
        patch("abt.commands.test.load_singular_tests", return_value=[]) as load_sing,
    ):
        await run_test_project(tmp_path, manifest=manifest, test_name="my_case")

    assert load_suites.call_args.kwargs["test_name"] == "my_case"
    assert load_sing.call_args.kwargs["test_name"] == "my_case"
