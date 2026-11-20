import asyncio

import pytest
from langchain_core.messages import AIMessage

from abt.infra.llm.loop_detection.middleware import _LoopDetectionState
from abt.infra.run_identity import bind_invocation_id_scope, get_invocation_id, run_id_context_scope
from abt.runtime.agent_build.background_subagent_middleware import (
    _LIVE_TASKS,
    _TASK_METADATA,
    BackgroundSubagentMiddleware,
    compute_private_state_keys,
    drain_live_tasks,
)
from abt.runtime.state import AbtAgentState


class _FakeRunnable:
    def __init__(self, response: dict, delay: float = 0.0):
        self._response = response
        self._delay = delay

    async def ainvoke(self, state, config):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._response


class _FakeRuntime:
    def __init__(self, state: dict, tool_call_id: str = "call-1"):
        self.state = state
        self.tool_call_id = tool_call_id


@pytest.mark.asyncio
async def test_start_then_check_returns_result_once_finished():
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    runtime = _FakeRuntime(state={"messages": []})
    start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))
    assert start_cmd.update["_abt_background_tasks"][task_id]["status"] == "running"

    await asyncio.sleep(0)  # let the background task run
    runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
    check_cmd = await check_tool.coroutine(task_id=task_id, runtime=runtime2)
    assert check_cmd.update["_abt_background_tasks"][task_id]["status"] == "success"
    assert check_cmd.update["_abt_background_tasks"][task_id]["result"] == "done"


@pytest.mark.asyncio
async def test_check_reports_lost_when_registry_entry_missing():
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    runtime = _FakeRuntime(
        state={
            "_abt_background_tasks": {
                "bgtask-missing": {"agent_name": "sub-a", "status": "running", "created_at": 0, "result": None}
            }
        }
    )
    result = await check_tool.coroutine(task_id="bgtask-missing", runtime=runtime)
    assert result.update["_abt_background_tasks"]["bgtask-missing"]["status"] == "lost"


class _FailingRunnable:
    async def ainvoke(self, state, config):
        raise RuntimeError("subagent blew up")


@pytest.mark.asyncio
async def test_check_reports_error_status_when_the_subagent_raises():
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": _FailingRunnable()}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-err")
    start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))

    await asyncio.sleep(0)
    runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
    check_cmd = await check_tool.coroutine(task_id=task_id, runtime=runtime2)
    entry = check_cmd.update["_abt_background_tasks"][task_id]
    assert entry["status"] == "error"
    assert "subagent blew up" in entry["result"]
    # The live registry entry is dropped even on the failure path.
    assert task_id not in _LIVE_TASKS


@pytest.mark.asyncio
async def test_cancel_marks_task_cancelled_and_cancels_the_live_task():
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]}, delay=10.0)
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    cancel_tool = next(t for t in mw.tools if t.name == "cancel_subagent_task")

    runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-cancel")
    start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))
    live = _LIVE_TASKS[task_id]

    runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
    # `cancel_subagent_task` must be an async tool: `Task.cancel()` is not
    # thread-safe, and a sync tool body runs off the event-loop thread.
    assert cancel_tool.coroutine is not None
    cancel_cmd = await cancel_tool.coroutine(task_id=task_id, runtime=runtime2)

    assert cancel_cmd.update["_abt_background_tasks"][task_id]["status"] == "cancelled"
    assert task_id not in _LIVE_TASKS
    assert live.cancelled() or live.cancelling()


@pytest.mark.asyncio
async def test_start_strips_private_state_keys_from_the_outbound_state():
    captured: dict = {}

    class _CapturingRunnable:
        async def ainvoke(self, state, config):
            captured.update(state)
            return {"messages": [AIMessage(content="done")]}

    mw = BackgroundSubagentMiddleware(
        [{"name": "sub-a", "description": "d", "runnable": _CapturingRunnable()}],
        private_state_keys=frozenset({"run_timeout_synthesis_requested"}),
    )
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")

    runtime = _FakeRuntime(
        state={"messages": [], "run_timeout_synthesis_requested": True, "carried": 1},
        tool_call_id="call-priv-out",
    )
    await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    await asyncio.sleep(0)

    assert "run_timeout_synthesis_requested" not in captured
    assert captured["carried"] == 1


@pytest.mark.asyncio
async def test_check_strips_private_state_keys_from_the_inbound_update():
    """A background subagent tripping its own run-timeout must not end the parent's run."""
    fake = _FakeRunnable(
        {"messages": [AIMessage(content="done")], "run_timeout_synthesis_requested": True, "files": {"a": "b"}}
    )
    mw = BackgroundSubagentMiddleware(
        [{"name": "sub-a", "description": "d", "runnable": fake}],
        private_state_keys=frozenset({"run_timeout_synthesis_requested"}),
    )
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-priv-in")
    start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))

    await asyncio.sleep(0)
    runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
    check_cmd = await check_tool.coroutine(task_id=task_id, runtime=runtime2)

    assert "run_timeout_synthesis_requested" not in check_cmd.update
    assert check_cmd.update["files"] == {"a": "b"}


def test_compute_private_state_keys_matches_deepagents_formula():
    class _Mw:
        state_schema = _LoopDetectionState

    keys = compute_private_state_keys(state_schema=AbtAgentState, middleware=[_Mw()])
    assert "loop_detection_synthesis_requested" in keys
    # Non-private abt state fields must stay mergeable.
    assert "_abt_background_tasks" not in keys


@pytest.mark.asyncio
async def test_finished_tasks_in_a_terminal_status_are_reaped_from_the_live_registry():
    async def _noop() -> dict:
        return {}

    done = asyncio.create_task(_noop())
    await done
    _LIVE_TASKS["bgtask-stale"] = done
    running = asyncio.create_task(_noop())
    await running
    _LIVE_TASKS["bgtask-unread"] = running

    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")

    runtime = _FakeRuntime(
        state={
            "messages": [],
            "_abt_background_tasks": {
                "bgtask-stale": {"agent_name": "sub-a", "status": "cancelled", "created_at": 0, "result": None},
                "bgtask-unread": {"agent_name": "sub-a", "status": "running", "created_at": 0, "result": None},
            },
        },
        tool_call_id="call-reap",
    )
    await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)

    assert "bgtask-stale" not in _LIVE_TASKS
    # A finished-but-unread task keeps its slot — its result is what the next check returns.
    assert "bgtask-unread" in _LIVE_TASKS
    _LIVE_TASKS.pop("bgtask-unread", None)


def _mw() -> BackgroundSubagentMiddleware:
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    return BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])


def test_pending_notice_is_none_when_no_tasks_running():
    mw = _mw()
    assert mw._pending_notice({}) is None
    assert mw._pending_notice({"_abt_background_tasks": {}}) is None


def test_pending_notice_flags_a_finished_unread_task():
    mw = _mw()
    task_id = "bgtask-1"

    class _DoneTask:
        def done(self) -> bool:
            return True

    _LIVE_TASKS[task_id] = _DoneTask()
    try:
        notice = mw._pending_notice({"_abt_background_tasks": {task_id: {"status": "running"}}})
    finally:
        _LIVE_TASKS.pop(task_id, None)
    assert notice is not None
    assert "finished" in notice
    assert task_id in notice


def test_pending_notice_flags_a_still_running_task():
    mw = _mw()
    task_id = "bgtask-2"

    class _PendingTask:
        def done(self) -> bool:
            return False

    _LIVE_TASKS[task_id] = _PendingTask()
    try:
        notice = mw._pending_notice({"_abt_background_tasks": {task_id: {"status": "running"}}})
    finally:
        _LIVE_TASKS.pop(task_id, None)
    assert notice is not None
    assert "still running" in notice


@pytest.mark.asyncio
async def test_drain_live_tasks_awaits_pending_tasks_and_clears_the_registry():
    async def _slow() -> str:
        await asyncio.sleep(0.01)
        return "finished"

    task = asyncio.create_task(_slow())
    _LIVE_TASKS["bgtask-drain"] = task

    await drain_live_tasks()

    assert task.done()
    assert "bgtask-drain" not in _LIVE_TASKS


@pytest.mark.asyncio
async def test_drain_live_tasks_tolerates_a_task_that_raised():
    async def _boom() -> None:
        raise RuntimeError("kaboom")

    task = asyncio.create_task(_boom())
    _LIVE_TASKS["bgtask-drain-err"] = task

    await drain_live_tasks()  # must not raise

    assert "bgtask-drain-err" not in _LIVE_TASKS


@pytest.mark.asyncio
async def test_drain_live_tasks_skips_already_done_tasks_without_gathering_them():
    """A finished task left over from a prior asyncio.run() loop must not be gathered —
    Task.done() is safe to call across loops, but gather()/await are not."""

    async def _noop() -> None:
        return None

    task = asyncio.create_task(_noop())
    await task
    _LIVE_TASKS["bgtask-stale-loop"] = task

    await drain_live_tasks()

    assert "bgtask-stale-loop" not in _LIVE_TASKS


@pytest.mark.asyncio
async def test_drain_live_tasks_awaits_tasks_spawned_by_tasks_it_is_draining():
    """A background task can itself call start_subagent_task, registering a *new*
    entry in `_LIVE_TASKS` while `drain_live_tasks` is already gathering the first
    round. The nested task must still be awaited before `drain_live_tasks` returns —
    otherwise `asyncio.run()` tears down the loop under it mid-flight (the
    `poll_no_progress` / "pool already closed" investigator-orphaning bug)."""

    async def _nested() -> str:
        await asyncio.sleep(0.01)
        return "nested done"

    spawned: dict[str, asyncio.Task] = {}

    async def _outer() -> str:
        await asyncio.sleep(0.005)
        nested_task = asyncio.create_task(_nested())
        spawned["bgtask-nested"] = nested_task
        _LIVE_TASKS["bgtask-nested"] = nested_task
        _TASK_METADATA["bgtask-nested"] = {"status": "running"}
        return "outer done"

    _LIVE_TASKS["bgtask-outer"] = asyncio.create_task(_outer())
    _TASK_METADATA["bgtask-outer"] = {"status": "running"}

    await drain_live_tasks()

    assert "bgtask-outer" not in _LIVE_TASKS
    assert "bgtask-nested" not in _LIVE_TASKS
    assert spawned["bgtask-nested"].done()
    _TASK_METADATA.pop("bgtask-outer", None)
    _TASK_METADATA.pop("bgtask-nested", None)


@pytest.mark.asyncio
async def test_drain_live_tasks_scopes_by_invocation_id_not_run_id():
    """`start_subagent_task` runs inside a per-agent `run_id_context_scope` that
    differs from the invocation id `drain_live_tasks` is called with (a
    subagent's own turn rebinds the run id for artifact/log naming). Scoping
    the drain by task_id prefix against the invocation id would then match
    nothing and silently drain zero tasks."""

    async def _quick() -> str:
        await asyncio.sleep(0.01)
        return "finished"

    with bind_invocation_id_scope("invoke-x"):
        with run_id_context_scope("run-agent-y"):
            task = asyncio.create_task(_quick())
            _LIVE_TASKS["bgtask-run-agent-y-call-1"] = task
            _TASK_METADATA["bgtask-run-agent-y-call-1"] = {
                "status": "running",
                "invocation_id": get_invocation_id(),
            }

        await drain_live_tasks(run_id="invoke-x")

    assert "bgtask-run-agent-y-call-1" not in _LIVE_TASKS
    assert task.done()
    _TASK_METADATA.pop("bgtask-run-agent-y-call-1", None)


@pytest.mark.asyncio
async def test_start_subagent_task_stamps_invocation_id_from_outer_scope():
    """`start_subagent_task` (not a hand-populated dict) must itself record the
    outer `bind_invocation_id_scope` id, not the inner per-agent run id, so
    `drain_live_tasks` can find it."""
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]}, delay=10.0)
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")

    with bind_invocation_id_scope("invoke-outer"):
        with run_id_context_scope("run-inner"):
            runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-invocation-stamp")
            start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
        task_id = next(iter(start_cmd.update["_abt_background_tasks"]))

        assert _TASK_METADATA[task_id]["invocation_id"] == "invoke-outer"

        await drain_live_tasks(run_id="invoke-outer")

    assert task_id not in _LIVE_TASKS
    _TASK_METADATA.pop(task_id, None)


@pytest.mark.asyncio
async def test_start_records_timestamps_and_description_in_metadata():
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")

    with run_id_context_scope("run-ts"):
        runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-ts")
        start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))
    entry = start_cmd.update["_abt_background_tasks"][task_id]
    assert entry["created_at"] == entry["last_updated_at"]
    assert entry["last_checked_at"] is None
    assert entry["description"] == "do it"
    await asyncio.sleep(0)
    _LIVE_TASKS.pop(task_id, None)
    _TASK_METADATA.pop(task_id, None)


@pytest.mark.asyncio
async def test_check_updates_last_checked_at():
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]}, delay=10.0)
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    with run_id_context_scope("run-check"):
        runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-check-ts")
        start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))

    runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
    await check_tool.coroutine(task_id=task_id, runtime=runtime2)
    assert _TASK_METADATA[task_id]["last_checked_at"] is not None

    _LIVE_TASKS.pop(task_id, None)
    live = _LIVE_TASKS.pop(task_id, None)
    if live is not None:
        live.cancel()
    _TASK_METADATA.pop(task_id, None)


@pytest.mark.asyncio
async def test_update_restarts_a_running_task_with_combined_instructions():
    captured_descriptions: list[str] = []

    class _CapturingRunnable:
        async def ainvoke(self, state, config):
            captured_descriptions.append(state["messages"][0].content)
            await asyncio.sleep(0.01)
            return {"messages": [AIMessage(content="second run done")]}

    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": _CapturingRunnable()}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    update_tool = next(t for t in mw.tools if t.name == "update_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    with run_id_context_scope("run-update"):
        runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-update")
        start_cmd = await start_tool.coroutine(description="original task", subagent_type="sub-a", runtime=runtime)
        task_id = next(iter(start_cmd.update["_abt_background_tasks"]))
        original_task = _LIVE_TASKS[task_id]

        runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
        update_cmd = await update_tool.coroutine(task_id=task_id, additional_instructions="also do X", runtime=runtime2)
        assert update_cmd.update["_abt_background_tasks"][task_id]["status"] == "running"
        assert original_task.cancelled() or original_task.cancelling()

        await asyncio.sleep(0.02)
        runtime3 = _FakeRuntime(state={"_abt_background_tasks": update_cmd.update["_abt_background_tasks"]})
        check_cmd = await check_tool.coroutine(task_id=task_id, runtime=runtime3)

    assert check_cmd.update["_abt_background_tasks"][task_id]["status"] == "success"
    assert captured_descriptions == ["original task\n\nAdditional instructions: also do X"]
    _TASK_METADATA.pop(task_id, None)


@pytest.mark.asyncio
async def test_update_rejects_a_non_running_task():
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    update_tool = next(t for t in mw.tools if t.name == "update_subagent_task")

    runtime = _FakeRuntime(
        state={"_abt_background_tasks": {"bgtask-x": {"agent_name": "sub-a", "status": "success", "result": "ok"}}}
    )
    result = await update_tool.coroutine(task_id="bgtask-x", additional_instructions="more", runtime=runtime)
    assert "not running" in result


@pytest.mark.asyncio
async def test_hard_timeout_marks_task_as_timeout_status():
    class _HangingRunnable:
        async def ainvoke(self, state, config):
            await asyncio.sleep(10.0)
            return {"messages": [AIMessage(content="too late")]}

    mw = BackgroundSubagentMiddleware(
        [{"name": "sub-a", "description": "d", "runnable": _HangingRunnable()}], timeout_seconds=0.01
    )
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-timeout")
    start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))

    await asyncio.sleep(0.05)
    runtime2 = _FakeRuntime(state={"_abt_background_tasks": start_cmd.update["_abt_background_tasks"]})
    check_cmd = await check_tool.coroutine(task_id=task_id, runtime=runtime2)
    assert check_cmd.update["_abt_background_tasks"][task_id]["status"] == "timeout"
    assert task_id not in _LIVE_TASKS
    _TASK_METADATA.pop(task_id, None)


@pytest.mark.asyncio
async def test_check_finds_a_task_started_via_ptc_bridge_when_checkpoint_state_is_empty():
    """Simulates the code-interpreter/PTC bridge: `Command.update` is discarded, so the
    checkpointed `_abt_background_tasks` dict never gets the entry. `_TASK_METADATA`
    (process-local, written directly by the tool body) must still make check/cancel work."""
    fake = _FakeRunnable({"messages": [AIMessage(content="done")]})
    mw = BackgroundSubagentMiddleware([{"name": "sub-a", "description": "d", "runnable": fake}])
    start_tool = next(t for t in mw.tools if t.name == "start_subagent_task")
    check_tool = next(t for t in mw.tools if t.name == "check_subagent_task")

    runtime = _FakeRuntime(state={"messages": []}, tool_call_id="call-ptc")
    start_cmd = await start_tool.coroutine(description="do it", subagent_type="sub-a", runtime=runtime)
    task_id = next(iter(start_cmd.update["_abt_background_tasks"]))

    await asyncio.sleep(0)
    # No `_abt_background_tasks` in state at all — as if the Command.update never landed.
    runtime2 = _FakeRuntime(state={})
    check_cmd = await check_tool.coroutine(task_id=task_id, runtime=runtime2)
    assert check_cmd.update["_abt_background_tasks"][task_id]["status"] == "success"
    _TASK_METADATA.pop(task_id, None)


@pytest.mark.asyncio
async def test_drain_live_tasks_is_scoped_to_the_given_run_id():
    async def _slow() -> str:
        await asyncio.sleep(10.0)
        return "finished"

    other_run_task = asyncio.create_task(_slow())
    _LIVE_TASKS["bgtask-run-a-call-1"] = other_run_task
    _TASK_METADATA["bgtask-run-a-call-1"] = {"status": "running", "invocation_id": "run-a"}
    this_run_task = asyncio.create_task(_slow())
    _LIVE_TASKS["bgtask-run-b-call-1"] = this_run_task
    _TASK_METADATA["bgtask-run-b-call-1"] = {"status": "running", "invocation_id": "run-b"}

    await drain_live_tasks(run_id="run-b")

    assert "bgtask-run-b-call-1" not in _LIVE_TASKS
    assert "bgtask-run-a-call-1" in _LIVE_TASKS
    # The drained invocation's metadata (which holds result strings) is forgotten; others stay.
    assert "bgtask-run-b-call-1" not in _TASK_METADATA
    assert "bgtask-run-a-call-1" in _TASK_METADATA
    other_run_task.cancel()
    _LIVE_TASKS.pop("bgtask-run-a-call-1", None)
    _TASK_METADATA.pop("bgtask-run-a-call-1", None)
    _TASK_METADATA.pop("bgtask-run-b-call-1", None)
