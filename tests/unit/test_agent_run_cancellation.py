"""A cancelled agent run must still clean up and leave a ``run_results.json`` behind."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from abt.contracts.confirmation import current_confirmation_gate
from abt.contracts.tools import current_isolated_run
from abt.core.orchestrator import run_agent_in_workspace
from abt.infra.io.workspace import active_run_dirs, agent_run_dir_var


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        name="slow_agent",
        system_prompt="test",
        few_shots=[],
        tools=[],
        subagents=[],
    )


@pytest.mark.asyncio
async def test_cancelled_run_releases_state_and_writes_cancelled_result(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def _hang(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(60)

    gate = object()
    run_results_dir = tmp_path / "target" / "run_results"
    with patch("abt.core.orchestrator.agent_run.execute_agent_in_workspace_core", new=_hang):
        task = asyncio.create_task(
            run_agent_in_workspace(
                _config(),
                "hello",
                thread_context=None,
                output_sink=None,
                deadline_check=None,
                thread_id=None,
                run_results_dir=run_results_dir,
                run_id="cancel-me",
                confirmation_gate=gate,  # type: ignore[arg-type]
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run_dir = run_results_dir / "cancel-me"
    assert run_dir.resolve() not in active_run_dirs(max_age_seconds=None)
    payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))["result"]
    assert payload["ok"] is False
    assert payload["warning"] == "cancelled"
    # Nothing leaked into the caller's context either.
    assert current_confirmation_gate.get() is None
    assert agent_run_dir_var.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_isolated_environments_live_exactly_as_long_as_the_run(tmp_path: Path, cancel: bool) -> None:
    seen: list[Path] = []

    async def _core(*_args, **_kwargs):
        scope = current_isolated_run.get()
        assert scope is not None
        seen.append(scope.directory())
        if cancel:
            await asyncio.sleep(60)
        raise RuntimeError("stop here; the run's own cleanup is what is under test")

    with patch("abt.core.orchestrator.agent_run.execute_agent_in_workspace_core", new=_core):
        task = asyncio.create_task(
            run_agent_in_workspace(
                _config(),
                "hello",
                thread_context=None,
                output_sink=None,
                deadline_check=None,
                thread_id=None,
                run_results_dir=tmp_path / "run_results",
                run_id="scoped",
            )
        )
        if cancel:
            async with asyncio.timeout(5):  # bounded: a run that never reached the core must fail, not hang
                while not seen:
                    await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
    assert len(seen) == 1 and not seen[0].exists()
    assert current_isolated_run.get() is None
