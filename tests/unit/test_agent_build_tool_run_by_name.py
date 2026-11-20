"""Tests for :meth:`AgentBuildTool.run_by_name` optional kwargs and config merge."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt import AgentBuildTool
from abt.contracts.types import RunResult
from abt.runtime import AgentConfig


@pytest.mark.asyncio
async def test_run_by_name_valid_temperature_override_merges_into_config() -> None:
    base = AgentConfig(name="leaf", system_prompt="sys", model_id="m0", model_kwargs={"temperature": 0.2})
    inst = MagicMock()
    inst.context = MagicMock()
    inst.context.run_results_dir = Path("/tmp/rr")
    inst._runtime = MagicMock()
    inst.get_config = AsyncMock(return_value=base)

    with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=RunResult(ok=True, text="ok")) as mock_run:
        await AgentBuildTool.run_by_name(inst, "leaf", "hi", temperature=0.9)

    passed_cfg = mock_run.await_args[0][0]
    assert passed_cfg.model_kwargs["temperature"] == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_run_by_name_invalid_temperature_logs_and_keeps_config_temperature(
    caplog: pytest.LogCaptureFixture,
) -> None:
    base = AgentConfig(name="leaf", system_prompt="sys", model_id="m0", model_kwargs={"temperature": 0.35})
    inst = MagicMock()
    inst.context = MagicMock()
    inst.context.run_results_dir = Path("/tmp/rr")
    inst._runtime = MagicMock()
    inst.get_config = AsyncMock(return_value=base)

    with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=RunResult(ok=True, text="ok")) as mock_run:
        with caplog.at_level(logging.WARNING, logger="abt"):
            await AgentBuildTool.run_by_name(inst, "leaf", "hi", temperature="not-a-float")

    passed_cfg = mock_run.await_args[0][0]
    assert passed_cfg.model_kwargs["temperature"] == pytest.approx(0.35)
    assert any("Invalid temperature override" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_run_by_name_model_id_override_strips_whitespace() -> None:
    base = AgentConfig(name="leaf", system_prompt="sys", model_id="old", model_kwargs={"temperature": 0.2})
    inst = MagicMock()
    inst.context = MagicMock()
    inst.context.run_results_dir = Path("/tmp/rr")
    inst._runtime = MagicMock()
    inst.get_config = AsyncMock(return_value=base)

    with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=RunResult(ok=True, text="ok")) as mock_run:
        await AgentBuildTool.run_by_name(inst, "leaf", "hi", model_id="  new-model  ")

    assert mock_run.await_args[0][0].model_id == "new-model"
