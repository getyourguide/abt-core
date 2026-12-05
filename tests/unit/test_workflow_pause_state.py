"""The saved pause round-trips through the checkpoint backend and is scoped to its workflow."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.checkpoint import CheckpointSpec
from abt.commands.dispatch_run.pause_state import WorkflowPauseStore
from abt.contracts.types import RunResult, RunStop


@pytest.mark.asyncio
async def test_pause_state_round_trips_and_is_scoped_to_its_workflow(tmp_path: Path) -> None:
    db = tmp_path / "durable" / "checkpoints.sqlite"
    spec = CheckpointSpec(backend="sqlite", config={"path": str(db)})
    store = WorkflowPauseStore(spec=spec, workspace_dir=tmp_path / "ws", approval_thread_id="slack::C1/thread")

    completions = [
        ("a", RunResult(ok=True, text="a out", agent_name="a", structured={"route": "x"})),
        ("c", RunResult(ok=True, text="c out", agent_name="c")),
        ("a", RunResult(ok=True, text="a again", agent_name="a")),
    ]
    await store.save(workflow="fan_out", paused_node="b", completions=completions)

    # A fresh store on the same backend (another process/pod, workspace gone) sees it.
    other = WorkflowPauseStore(spec=spec, workspace_dir=tmp_path / "other-ws", approval_thread_id="slack::C1/thread")
    loaded = await other.load(workflow="fan_out")
    assert loaded is not None
    assert loaded.paused_node == "b"
    assert [n for n, _ in loaded.completions] == ["a", "c", "a"]
    assert loaded.completions[0][1].structured == {"route": "x"}
    assert loaded.completions[2][1].text == "a again"
    assert await other.load(workflow="other") is None
    assert not (tmp_path / "ws" / "target").exists()

    await store.clear()
    assert await other.load(workflow="fan_out") is None


@pytest.mark.asyncio
async def test_pause_state_is_keyed_by_approval_thread(tmp_path: Path) -> None:
    spec = CheckpointSpec(backend="sqlite", config={"path": str(tmp_path / "c.sqlite")})
    one = WorkflowPauseStore(spec=spec, workspace_dir=None, approval_thread_id="t1")
    two = WorkflowPauseStore(spec=spec, workspace_dir=None, approval_thread_id="t2")
    await one.save(workflow="p", paused_node="x", completions=[])
    assert await two.load(workflow="p") is None
    assert (await one.load(workflow="p")) is not None


@pytest.mark.asyncio
async def test_pause_state_keeps_the_stop_of_a_completed_node(tmp_path: Path) -> None:
    """A resumed downstream agent must still be told its upstream was stopped."""
    spec = CheckpointSpec(backend="sqlite", config={"path": str(tmp_path / "checkpoints.sqlite")})
    store = WorkflowPauseStore(spec=spec, workspace_dir=None, approval_thread_id="t")
    stop = RunStop(kind="loop_detected", detector="ping_pong", reason="a<->b")
    completions = [
        ("a", RunResult(ok=True, text="partial", agent_name="a", warning="loop_detected", stop=stop)),
        ("b", RunResult(ok=True, text="done", agent_name="b")),
    ]
    await store.save(workflow="w", paused_node="c", completions=completions)

    loaded = await store.load(workflow="w")
    assert loaded is not None
    assert loaded.completions[0][1].stop == stop
    assert loaded.completions[1][1].stop is None


@pytest.mark.asyncio
async def test_pause_state_keeps_withheld_exposures_of_a_completed_node(tmp_path: Path) -> None:
    """A skipped node's raw output must not reach its exposure after an approval pause and resume."""
    spec = CheckpointSpec(backend="sqlite", config={"path": str(tmp_path / "checkpoints.sqlite")})
    store = WorkflowPauseStore(spec=spec, workspace_dir=None, approval_thread_id="t")
    completions = [("a", RunResult(ok=True, text="raw", agent_name="a", exposures_withheld="gate said no"))]
    await store.save(workflow="w", paused_node="b", completions=completions)

    loaded = await store.load(workflow="w")
    assert loaded is not None
    assert loaded.completions[0][1].exposures_withheld == "gate said no"
