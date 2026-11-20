"""Unit tests for WorkerRunner — the execution plane for distributed `abt watch`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from abt.commands.clean import RunPruneStats, prune_run_results
from abt.watch.invoke_config import DEFAULT_RUN_TTL_SECONDS, InvokeApiConfig
from abt.watch.models import DispatchRequest
from abt.watch.queue import MAX_CONSECUTIVE_QUEUE_FAILURES, FailureStreak
from abt.watch.worker import WorkerRunner


@pytest.fixture(autouse=True)
def _workspace_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``WorkerRunner.run`` owns ``<workspace>/logs/abt.log``; most tests here use ``Path("/tmp")`` as project root."""
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))


class _FakeQueue:
    """Yields a canned frame sequence then blocks until stopped, mirroring RedisQueue.consume()."""

    def __init__(self, wires: list) -> None:
        self._wires = wires
        self.hygiene_sweep_calls = 0
        self.acks_late = False
        self.read_streak = FailureStreak()

    async def consume(self, stop_flag: asyncio.Event, **_kw):
        for i, wire in enumerate(self._wires):
            if stop_flag.is_set():
                return
            yield f"entry-{i}", wire
        await stop_flag.wait()

    async def hygiene_sweep(self) -> None:
        self.hygiene_sweep_calls += 1

    async def keep_claimed(self, entry_ids) -> None:
        pass

    async def reclaim_pending(self, **_hooks):
        return
        yield  # pragma: no cover - makes this an async generator


class _BatchFakeQueue:
    """Mirrors RedisQueue.consume()'s real batching: ``stop_flag`` is only rechecked
    *between* whole batches (like one XREADGROUP call), never between individual
    entries within a batch already fetched — unlike ``_FakeQueue`` above, which
    (unrealistically) checks before every single entry."""

    def __init__(self, batches: list[list]) -> None:
        self._batches = batches
        self.acks_late = True
        self.claim_refresh_seconds = 3600.0

    async def consume(self, stop_flag: asyncio.Event, **_kw):
        counter = 0
        for batch in self._batches:
            if stop_flag.is_set():
                return
            for wire in batch:
                yield f"entry-{counter}", wire
                counter += 1
        await stop_flag.wait()

    async def hygiene_sweep(self) -> None:
        pass

    async def keep_claimed(self, entry_ids) -> None:
        pass

    async def reclaim_pending(self, **_hooks):
        return
        yield  # pragma: no cover - makes this an async generator


class TestWorkerConsoleLogging:
    """The worker service must log to its console, however it enters the ``abt.log`` capture."""

    async def test_a_started_worker_has_console_logging(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Regression: ``run()`` took ``abt.log`` before setting up logging, so the SDK-hosted service (the
        k8s ``consume`` pod) lost every INFO/WARNING line and showed only the errors the CLI console admits."""
        monkeypatch.delenv("ABT_LOG_LEVEL", raising=False)
        names = [None, "abt", "abt.watch"]
        saved = [(logging.getLogger(n), logging.getLogger(n).handlers[:], logging.getLogger(n).level) for n in names]
        # Cleared inside the test, not in a fixture: pytest re-attaches its own capture handlers to root at the
        # start of the call phase, and with one present the service would look configured for the wrong reason.
        for n in names:
            logging.getLogger(n).handlers.clear()
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(Path("/tmp"), queue)

        async def fake_submit(request: DispatchRequest) -> None:
            await runner.stop()

        try:
            with patch.object(runner._executor, "submit", side_effect=fake_submit):
                await asyncio.wait_for(runner.run(), timeout=2.0)

            consoles = [h for h in logging.getLogger().handlers if not isinstance(h, logging.FileHandler)]
            assert consoles, "the worker service would log nothing to its console"
            assert min(h.level for h in consoles) <= logging.INFO
        finally:
            for lg, handlers, level in saved:
                lg.handlers[:] = handlers
                lg.setLevel(level)


class TestWorkerRunnerConsumeLoop:
    async def test_submits_each_request_to_executor(self) -> None:
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}, {"v": 1, "selector": "wf2"}])
        runner = WorkerRunner(Path("/tmp"), queue)

        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            if len(submitted) == 2:
                await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert [r.selector for r in submitted] == ["wf1", "wf2"]

    _PROGRESS_WIRE = {
        "v": 1,
        "selector": "wf1",
        "event": {"scope_id": "C1", "thread_id": "100.0", "event_id": "101.5"},
        "progress": {"credentials": "slack", "status": True, "reaction": "eyes"},
    }

    async def test_wire_progress_becomes_an_on_complete_that_clears_it(self) -> None:
        """The producer's callback can't cross the queue, so the worker must rebuild one from the
        data it sent — resolving credentials from its own profile."""
        queue = _FakeQueue([self._PROGRESS_WIRE])
        runner = WorkerRunner(Path("/tmp"), queue)
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            await runner.stop()

        with (
            patch.object(runner._executor, "submit", side_effect=fake_submit),
            patch("abt.watch.runner.ProfileSelection.credentials", return_value={"bot_token": "xoxb-1"}) as creds,
            patch("abt.watch.worker.clear_progress_from_wire", AsyncMock()) as clear,
        ):
            await asyncio.wait_for(runner.run(), timeout=2.0)
            assert submitted[0].on_complete is not None
            await submitted[0].on_complete()

        creds.assert_called_once_with(Path("/tmp"), "slack")
        clear.assert_awaited_once_with(
            self._PROGRESS_WIRE["progress"],
            self._PROGRESS_WIRE["event"],
            credentials={"bot_token": "xoxb-1"},
            status_refs=queue,
            owner="wf1",
        )

    async def test_credentials_are_resolved_off_the_event_loop(self) -> None:
        """Regression: resolving may read profiles.yaml from disk, and this runs on the worker's loop while
        other dispatches are in flight."""
        queue = _FakeQueue([self._PROGRESS_WIRE])
        runner = WorkerRunner(Path("/tmp"), queue)
        submitted: list[DispatchRequest] = []
        resolved_on: list[int] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            await runner.stop()

        def _credentials(*_args: Any) -> dict[str, Any]:
            resolved_on.append(threading.get_ident())
            return {"bot_token": "xoxb-1"}

        with (
            patch.object(runner._executor, "submit", side_effect=fake_submit),
            patch("abt.watch.runner.ProfileSelection.credentials", side_effect=_credentials),
            patch("abt.watch.worker.clear_progress_from_wire", AsyncMock()),
        ):
            await asyncio.wait_for(runner.run(), timeout=2.0)
            await submitted[0].on_complete()

        assert resolved_on
        assert resolved_on[0] != threading.get_ident()

    async def test_trigger_without_a_credentials_namespace_clears_with_the_env_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A trigger with no `credentials:` ships `credentials: None`; the worker must not try to load a
        profile for it, and falls back to SLACK_BOT_TOKEN like the trigger plane does."""
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
        wire = {**self._PROGRESS_WIRE, "progress": {"credentials": None, "status": True, "reaction": None}}
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))

        with (
            patch.object(runner._executor, "submit", AsyncMock()) as submit,
            patch("abt.watch.runner.ProfileSelection.load") as load,
            patch("abt.watch.sources.slack.clear_slack_progress", AsyncMock()) as clear,
        ):
            await runner._process_wire("entry-1", wire)
            await submit.await_args.args[0].on_complete()

        load.assert_not_called()
        assert clear.call_args.kwargs["bot_token"] == "xoxb-env"
        assert clear.call_args.kwargs["status"] is True

    async def test_a_non_string_credentials_namespace_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The namespace comes off a queue like every other field of `progress`; a junk value must not
        reach the profile lookup."""
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
        wire = {**self._PROGRESS_WIRE, "progress": {"credentials": ["slack"], "status": True, "reaction": None}}
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))

        with (
            patch.object(runner._executor, "submit", AsyncMock()) as submit,
            patch("abt.watch.runner.ProfileSelection.load") as load,
            patch("abt.watch.sources.slack.clear_slack_progress", AsyncMock()) as clear,
        ):
            await runner._process_wire("entry-1", wire)
            await submit.await_args.args[0].on_complete()

        load.assert_not_called()
        assert clear.call_args.kwargs["bot_token"] == "xoxb-env"

    async def test_wire_without_progress_gets_no_on_complete(self) -> None:
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(Path("/tmp"), queue)
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert submitted[0].on_complete is None

    async def test_redelivered_entry_also_gets_the_clear_hook(self) -> None:
        """A reclaimed entry goes through the same _process_wire, so a crashed worker's job
        still clears its indicator when another worker finishes it."""
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))

        with patch.object(runner._executor, "submit", AsyncMock()) as submit:
            await runner._process_wire("entry-9", self._PROGRESS_WIRE, delivery_count=3)

        assert submit.await_args.args[0].on_complete is not None

    async def test_dict_missing_selector_key_is_skipped_not_submitted(self) -> None:
        """from_wire() raises E_DISPATCH_REQUEST_INVALID on a missing/empty selector —
        the worker must log and skip it, not submit a request that would mis-dispatch."""
        queue = _FakeQueue([{"no": "selector key"}, {"v": 1, "selector": "wf-good"}])
        runner = WorkerRunner(Path("/tmp"), queue)
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert len(submitted) == 1
        assert submitted[0].selector == "wf-good"

    async def test_non_dict_wire_is_skipped_not_raised(self) -> None:
        """A genuinely malformed wire payload (not even a dict) does raise inside
        from_wire() — the worker must skip it and keep consuming, not crash."""
        queue = _FakeQueue(["not a dict at all", {"v": 1, "selector": "wf-good"}])
        runner = WorkerRunner(Path("/tmp"), queue)
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert len(submitted) == 1
        assert submitted[0].selector == "wf-good"

    async def test_stop_drains_in_flight_before_returning(self) -> None:
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(Path("/tmp"), queue, shutdown_timeout=2.0)
        drain_called = []

        real_drain = runner._executor.drain

        async def spy_drain():
            drain_called.append(True)
            await real_drain()

        async def fake_submit(request: DispatchRequest) -> None:
            await runner.stop()

        with (
            patch.object(runner._executor, "submit", side_effect=fake_submit),
            patch.object(runner._executor, "drain", side_effect=spy_drain),
        ):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert drain_called == [True]

    async def test_stop_mid_batch_does_not_abandon_already_claimed_entries(self) -> None:
        """RedisQueue.consume() only rechecks its stop flag between whole
        XREADGROUP batches, not between individual entries within one already-fetched
        batch — those are already claimed in this consumer's PEL (acks_late) the
        moment XREADGROUP returned them. Calling stop() while processing entry 1 of a
        3-entry batch must not abandon entries 2 and 3 claimed-but-never-submitted;
        they must still reach the executor before run() returns."""
        queue = _BatchFakeQueue(
            [[{"v": 1, "selector": "wf1"}, {"v": 1, "selector": "wf2"}, {"v": 1, "selector": "wf3"}]]
        )
        runner = WorkerRunner(Path("/tmp"), queue)
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            if len(submitted) == 1:
                await runner.stop()  # mid-batch: entries 2 and 3 are already claimed

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert [r.selector for r in submitted] == ["wf1", "wf2", "wf3"]

    async def test_stop_mid_batch_with_saturated_executor_times_out_instead_of_hanging(self) -> None:
        """LocalExecutor.submit() deliberately blocks on its concurrency
        semaphore when every slot is already busy. Once stop() has been called, draining
        a still-claimed batch entry must not hang forever waiting for a slot that never
        frees — it gives up on that entry after shutdown_timeout (left claimed-but-unacked,
        picked up later by the normal reclaim path) instead of stalling shutdown."""
        queue = _BatchFakeQueue([[{"v": 1, "selector": "wf1"}, {"v": 1, "selector": "wf2"}]])
        runner = WorkerRunner(Path("/tmp"), queue, shutdown_timeout=0.05)
        calls = 0

        async def blocking_submit(request: DispatchRequest) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                await runner.stop()  # entry 2 is now claimed-but-unprocessed, mid-batch
                return
            await asyncio.Event().wait()  # never resolves — simulates a saturated semaphore

        with patch.object(runner._executor, "submit", side_effect=blocking_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert calls == 2  # entry 2's submit was attempted, then abandoned on timeout

    async def test_shutdown_drain_deadline_does_not_multiply_across_several_stuck_entries(self) -> None:
        """The drain budget must be one overall deadline, not a
        fresh `shutdown_timeout` per remaining entry. A permanently-hung entry can only
        ever be attempted once regardless (the loop breaks on its first TimeoutError
        either way), so this uses entries that each *succeed* just under the budget —
        the case that actually distinguishes the two implementations: the old bug handed
        every remaining entry a full fresh `shutdown_timeout`, so several near-budget
        entries would each succeed and the batch would drain in N * shutdown_timeout;
        the fix shares one deadline, so only as many entries as fit the *original*
        shutdown_timeout get attempted before the rest are abandoned."""
        queue = _BatchFakeQueue(
            [
                [
                    {"v": 1, "selector": "wf1"},
                    {"v": 1, "selector": "wf2"},
                    {"v": 1, "selector": "wf3"},
                    {"v": 1, "selector": "wf4"},
                ]
            ]
        )
        runner = WorkerRunner(Path("/tmp"), queue, shutdown_timeout=0.1)
        calls = 0

        async def near_budget_submit(request: DispatchRequest) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                await runner.stop()  # entries 2, 3, 4 are now claimed-but-unprocessed
                return
            await asyncio.sleep(0.08)  # succeeds, but eats most of a fresh shutdown_timeout

        with patch.object(runner._executor, "submit", side_effect=near_budget_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        # Old per-entry-budget bug: entries 2, 3, 4 would each get a fresh 0.1s and each
        # succeed in 0.08s -> all 4 submitted (calls == 4). Fixed: entry 2 succeeds
        # (0.08s), leaving ~0.02s of the ONE shared deadline — entry 3's 0.08s attempt
        # exceeds that remainder and times out; entry 4 is never even attempted. This
        # call count alone distinguishes the two implementations, so it's asserted
        # instead of wall-clock elapsed time, which is flaky under loaded CI runners.
        assert calls == 3  # entry 1 (immediate), entry 2 (succeeds), entry 3 (times out)

    async def test_hygiene_sweep_runs_immediately_on_startup(self) -> None:
        """The first sweep must not wait a full ``hygiene_interval`` after
        startup — a huge interval (never fires via the sleep) still gets one
        immediate sweep before run() even starts consuming."""
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(Path("/tmp"), queue, hygiene_interval=3600.0)

        async def fake_submit(request: DispatchRequest) -> None:
            # Yield control so the hygiene task (merely scheduled via create_task in
            # run(), not yet run) gets a chance to execute its immediate sweep before
            # this single-entry queue drains and stop() ends the run.
            await asyncio.sleep(0)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert queue.hygiene_sweep_calls >= 1

    async def test_hygiene_sweep_runs_periodically(self) -> None:
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(Path("/tmp"), queue, hygiene_interval=0.01)

        async def fake_submit(request: DispatchRequest) -> None:
            # Give the hygiene loop's (shrunk) interval a chance to fire again
            # before stop() cancels it in run()'s finally block.
            await asyncio.sleep(0.05)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert queue.hygiene_sweep_calls >= 2  # immediate sweep + at least one periodic one

    async def test_hygiene_sweep_failure_does_not_kill_the_loop(self) -> None:
        """Regression: one bad sweep (e.g. a Redis blip) must not silently end
        housekeeping for the rest of the process lifetime — the loop must log
        and keep retrying on the next interval, not die with an unretrieved
        task exception."""
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        queue.hygiene_sweep = AsyncMock(side_effect=[RuntimeError("redis blip"), None, None])

        runner = WorkerRunner(Path("/tmp"), queue, hygiene_interval=0.01)

        async def fake_submit(request: DispatchRequest) -> None:
            # Let the hygiene loop fire a few times (first raises, rest succeed)
            # before stopping.
            await asyncio.sleep(0.08)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        # Task must have kept running past the first (raising) call.
        assert queue.hygiene_sweep.call_count >= 2

    async def test_hygiene_loop_resubmits_reclaimed_entries(self) -> None:
        """The reap loop (reclaim_pending) is folded into the existing hygiene tick,
        not a separate task — this confirms a reclaimed entry actually gets re-dispatched.
        Uses the immediate startup sweep, not a shrunk interval, since the whole
        point is that a reclaim doesn't wait on the periodic timer at all."""
        queue = _FakeQueue([])

        async def reclaim_pending(**_hooks):
            yield "entry-1", {"v": 1, "selector": "reclaimed-wf"}, 2

        queue.reclaim_pending = reclaim_pending
        runner = WorkerRunner(Path("/tmp"), queue, hygiene_interval=3600.0)
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert len(submitted) == 1
        assert submitted[0].selector == "reclaimed-wf"
        assert submitted[0].delivery_count == 2
        assert submitted[0].entry_id == "entry-1"

    async def test_hygiene_loop_skips_reclaim_of_still_in_flight_entry(self) -> None:
        """XAUTOCLAIM only knows an entry has been idle too long, not whether this
        worker is still legitimately running it — a slow-but-healthy dispatch must
        not get resubmitted to itself by the same worker's own reclaim sweep."""
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        started = asyncio.Event()

        async def reclaim_pending():
            # Real XAUTOCLAIM only reclaims entries idle past reclaim_idle_seconds, so a
            # freshly-submitted entry is never a real race there — this fake queue has no
            # such gating, so it must wait for the live dispatch to actually be in flight
            # (the immediate-startup sweep can otherwise race ahead of the very first
            # submit() marking entry-0 in-flight).
            await started.wait()
            yield "entry-0", {"v": 1, "selector": "wf1"}, 2  # same entry_id as the live dispatch below

        queue.reclaim_pending = reclaim_pending
        runner = WorkerRunner(Path("/tmp"), queue, hygiene_interval=0.01)
        run_calls = 0
        release = asyncio.Event()

        async def slow_run_workflow(*_a: object, **_k: object) -> None:
            nonlocal run_calls
            run_calls += 1
            started.set()
            await release.wait()

        with patch.object(runner._executor, "_run_workflow", side_effect=slow_run_workflow):
            run_task = asyncio.create_task(runner.run())
            await asyncio.wait_for(started.wait(), timeout=1.0)
            await asyncio.sleep(0.1)  # several hygiene ticks fire while still in-flight
            release.set()
            await runner.stop()
            await asyncio.wait_for(run_task, timeout=2.0)

        assert run_calls == 1  # the reclaim tick(s) must not have triggered a second dispatch

    async def test_unexpected_crash_propagates_not_swallowed(self) -> None:
        """RedisQueue.consume() already retries every expected failure internally —
        an exception escaping it means a real bug. run() must re-raise (after
        cleanup) rather than exit quietly, or a supervisor/k8s never learns the
        process actually crashed (it would see exit code 0)."""

        class _BrokenQueue:
            acks_late = False

            async def consume(self, stop_flag: asyncio.Event, **_kw):
                raise RuntimeError("boom")
                yield  # pragma: no cover - makes this an async generator

            async def hygiene_sweep(self) -> None:
                pass

            async def reclaim_pending(self):
                return
                yield  # pragma: no cover - makes this an async generator

        runner = WorkerRunner(Path("/tmp"), _BrokenQueue())

        with pytest.raises(RuntimeError, match="boom"):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert runner._last_error == "RuntimeError"
        assert runner._running is False

    async def test_running_resets_on_bare_cancellation(self) -> None:
        """A supervisor cancelling the run() task directly (not via stop()) must
        still leave health_status() reporting running=false — otherwise a
        health check racing the teardown sees a lie. run() catches
        CancelledError internally (cleanup, then a normal return) rather than
        re-raising, so the task itself completes without error."""
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        assert runner._running is True

        task.cancel()
        await task  # swallowed internally — completes normally, not cancelled

        assert runner._running is False


class TestWorkerRunnerHealth:
    def test_health_status_reflects_running_and_executor_stats(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))
        runner._running = True
        code, payload = runner.health_status()
        assert code == 200
        assert payload["healthy"] is True
        assert payload["running"] is True
        assert "dispatched" in payload  # merged from LocalExecutor.stats()

    async def test_health_status_reports_queue_lag(self) -> None:
        class _LagQueue(_FakeQueue):
            async def lag(self) -> int | None:
                return 42

        runner = WorkerRunner(Path("/tmp"), _LagQueue([]))
        assert runner.health_status()[1]["queue_lag"] is None  # unknown until the first lookup
        task = asyncio.create_task(runner._lag_loop())
        await asyncio.sleep(0)
        task.cancel()
        await task
        assert runner.health_status()[1]["queue_lag"] == 42

    async def test_health_status_reports_dlq_depth_even_when_lag_lookup_fails(self) -> None:
        class _DlqQueue(_FakeQueue):
            async def lag(self) -> int | None:
                raise ConnectionError("redis down")

            async def dlq_depth(self) -> int | None:
                return 3

        runner = WorkerRunner(Path("/tmp"), _DlqQueue([]))
        task = asyncio.create_task(runner._lag_loop())
        await asyncio.sleep(0)
        task.cancel()
        await task
        payload = runner.health_status()[1]
        assert payload["dlq_depth"] == 3
        assert payload["queue_lag"] is None

    async def test_queue_lag_survives_a_queue_without_dlq_depth(self) -> None:
        class _LagOnlyQueue(_FakeQueue):
            async def lag(self) -> int | None:
                return 9

        runner = WorkerRunner(Path("/tmp"), _LagOnlyQueue([]))
        task = asyncio.create_task(runner._lag_loop())
        await asyncio.sleep(0)
        task.cancel()
        await task
        payload = runner.health_status()[1]
        assert payload["queue_lag"] == 9
        assert payload["dlq_depth"] is None

    async def test_queue_lag_resets_to_unknown_when_lookup_fails(self) -> None:
        class _BrokenLagQueue(_FakeQueue):
            async def lag(self) -> int | None:
                raise ConnectionError("redis down")

        runner = WorkerRunner(Path("/tmp"), _BrokenLagQueue([]))
        runner._queue_lag = 7
        task = asyncio.create_task(runner._lag_loop())
        await asyncio.sleep(0)
        task.cancel()
        await task
        assert runner.health_status()[1]["queue_lag"] is None

    def test_health_status_unhealthy_when_not_running(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))
        runner._running = False
        code, payload = runner.health_status()
        assert code == 503
        assert payload["healthy"] is False

    def test_health_status_unhealthy_on_last_error(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))
        runner._running = True
        runner._last_error = "boom"
        code, payload = runner.health_status()
        assert code == 503
        assert payload["last_error"] == "boom"


class TestWorkerRunnerQueueHealth:
    def test_unhealthy_after_consecutive_read_failures_and_recovers(self) -> None:
        queue = _FakeQueue([])
        runner = WorkerRunner(Path("/tmp"), queue)
        runner._running = True
        queue.read_streak.success()

        for _ in range(MAX_CONSECUTIVE_QUEUE_FAILURES - 1):
            queue.read_streak.failure()
        code, payload = runner.health_status()
        assert code == 200
        assert payload["queue_consecutive_read_failures"] == MAX_CONSECUTIVE_QUEUE_FAILURES - 1

        queue.read_streak.failure()
        code, payload = runner.health_status()
        assert code == 503
        assert payload["healthy"] is False
        assert payload["queue_consecutive_read_failures"] == MAX_CONSECUTIVE_QUEUE_FAILURES
        assert payload["queue_last_successful_read_at"] is not None

        queue.read_streak.success()
        code, payload = runner.health_status()
        assert code == 200
        assert payload["queue_consecutive_read_failures"] == 0


class TestWorkerRunnerStop:
    async def test_stop_before_run_is_safe(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))
        await runner.stop()  # _stop_event is None — must not raise
        assert runner._running is False


class TestRunRetentionPolicyValidation:
    """``run_retention=`` is a public SDK parameter, so the invariant lives on the
    dataclass rather than only on the CLI flags that also feed it."""

    def test_a_negative_budget_is_rejected_rather_than_deleting_everything(self) -> None:
        """The budget rule is the only one allowed to override keep/keep_failed, so a
        negative ceiling evicts every survivor on the first sweep — a typo'd flag or
        env var silently destroying the whole run history, protected failures included.
        """
        from abt.watch.worker import RunRetentionPolicy

        with pytest.raises(ValueError, match="max_total_bytes must be >= 0"):
            RunRetentionPolicy(keep=50, keep_failed=10, max_total_bytes=-1)

    def test_a_non_positive_sweep_interval_is_rejected(self) -> None:
        """``sleep(0)`` in the retention loop is a busy spin walking the disk."""
        from abt.watch.worker import RunRetentionPolicy

        with pytest.raises(ValueError, match="sweep_interval must be > 0"):
            RunRetentionPolicy(keep=1, sweep_interval=0.0)

    @pytest.mark.parametrize(
        "kwargs",
        [{"keep": -1}, {"older_than_days": -1.0}, {"keep_failed": -1}],
        ids=["keep", "older_than_days", "keep_failed"],
    )
    def test_negative_limits_are_rejected(self, kwargs: dict[str, float]) -> None:
        from abt.watch.worker import RunRetentionPolicy

        with pytest.raises(ValueError, match="must be >= 0"):
            RunRetentionPolicy(**kwargs)  # type: ignore[arg-type]

    def test_zero_and_none_remain_legal(self) -> None:
        """Zero is meaningful throughout: ``keep=0`` keeps nothing by count,
        ``older_than_days=0`` means nothing is too new to delete, and an unset limit
        stays unset. Only negatives are rejected."""
        from abt.watch.worker import RunRetentionPolicy

        policy = RunRetentionPolicy(keep=0, older_than_days=0.0, max_total_bytes=0, keep_failed=0)
        assert policy.enabled


class TestWorkerRunResultsRetention:
    @pytest.fixture(autouse=True)
    def _isolated_workspace_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Other tests in the suite may leave AGENT_WORKSPACE_DIR set (see
        # test_track_b_invariants.py), which would redirect resolve_agent_workspace_dir()
        # away from tmp_path and make every sweep here silently prune the wrong directory.
        monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    async def test_sweep_prunes_run_results_on_the_hygiene_tick(self, tmp_path: Path) -> None:
        from abt.watch.worker import RunRetentionPolicy

        run_results = tmp_path / "target" / "run_results"
        run_results.mkdir(parents=True)
        for i in range(4):
            d = run_results / f"run_{i}"
            d.mkdir()
            (d / "artifact.json").write_text("{}", encoding="utf-8")
            stamp = time.time() - (i * 86400)
            os.utime(d, (stamp, stamp))

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(
            tmp_path,
            queue,
            hygiene_interval=3600.0,
            run_retention=RunRetentionPolicy(keep=1, sweep_interval=3600.0),
        )

        async def fake_submit(request: DispatchRequest) -> None:
            # The sweep runs off the loop now (asyncio.to_thread), so stopping the
            # worker on the next tick would cancel it mid-walk. Wait for the real
            # completion signal instead of racing a sleep against a thread.
            await runner._sweep_completed.wait()
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert {p.name for p in run_results.iterdir()} == {"run_0"}

    async def test_sweep_is_off_when_no_policy_is_given(self, tmp_path: Path) -> None:
        """Default construction must not delete anything — a worker that silently
        started GCing an operator's run history on upgrade would be a nasty surprise."""
        run_results = tmp_path / "target" / "run_results"
        run_results.mkdir(parents=True)
        for i in range(3):
            (run_results / f"run_{i}").mkdir()

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(tmp_path, queue, hygiene_interval=3600.0)

        async def fake_submit(request: DispatchRequest) -> None:
            await asyncio.sleep(0)
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert len(list(run_results.iterdir())) == 3

    async def test_sweep_skips_an_in_flight_run_dir(self, tmp_path: Path) -> None:
        from abt.infra.io.workspace import register_active_run_dir, unregister_active_run_dir
        from abt.watch.worker import RunRetentionPolicy

        run_results = tmp_path / "target" / "run_results"
        run_results.mkdir(parents=True)
        live = run_results / "live"
        live.mkdir()
        dead = run_results / "dead"
        dead.mkdir()
        old = time.time() - (99 * 86400)
        os.utime(live, (old, old))
        os.utime(dead, (old, old))

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(
            tmp_path,
            queue,
            hygiene_interval=3600.0,
            run_retention=RunRetentionPolicy(keep=0, sweep_interval=3600.0),
        )

        async def fake_submit(request: DispatchRequest) -> None:
            # The sweep runs off the loop now (asyncio.to_thread), so stopping the
            # worker on the next tick would cancel it mid-walk. Wait for the real
            # completion signal instead of racing a sleep against a thread.
            await runner._sweep_completed.wait()
            await runner.stop()

        register_active_run_dir(live)
        try:
            with patch.object(runner._executor, "submit", side_effect=fake_submit):
                await asyncio.wait_for(runner.run(), timeout=2.0)
        finally:
            unregister_active_run_dir(live)

        assert live.exists()
        assert not dead.exists()

    async def test_prune_failure_does_not_kill_the_retention_loop(self, tmp_path: Path) -> None:
        """Same contract as the queue sweep: one bad prune (an unreadable directory,
        a disk blip) must not end GC for the rest of the process lifetime. Without
        this, the only symptom is an unretrieved task exception and a disk that
        quietly stops being cleaned."""
        from abt.watch.worker import RunRetentionPolicy

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(
            tmp_path,
            queue,
            hygiene_interval=3600.0,
            run_retention=RunRetentionPolicy(keep=1, sweep_interval=0.01),
        )

        async def fake_submit(request: DispatchRequest) -> None:
            await asyncio.sleep(0.08)
            await runner.stop()

        with (
            patch("abt.watch.worker.prune_run_results", side_effect=OSError("disk on fire")) as pruner,
            patch.object(runner._executor, "submit", side_effect=fake_submit),
        ):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        # Kept retrying past the first raise instead of dying silently.
        assert pruner.call_count >= 2

    async def test_retention_loop_is_not_started_when_disabled(self, tmp_path: Path) -> None:
        """No policy, no task — a disabled feature should cost nothing at runtime."""
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(tmp_path, queue, hygiene_interval=3600.0)

        async def fake_submit(request: DispatchRequest) -> None:
            await asyncio.sleep(0)
            await runner.stop()

        with patch("abt.watch.worker.prune_run_results") as pruner:
            with patch.object(runner._executor, "submit", side_effect=fake_submit):
                await asyncio.wait_for(runner.run(), timeout=2.0)

        pruner.assert_not_called()

    async def test_retention_uses_its_own_interval_not_hygiene(self, tmp_path: Path) -> None:
        """Disk GC must not be paced by a knob named for queue reclaim timing: an
        operator tuning --reclaim-idle-seconds should not silently change how fast
        their disk fills."""
        from abt.watch.worker import RunRetentionPolicy

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(
            tmp_path,
            queue,
            hygiene_interval=3600.0,  # queue sweep effectively never fires again
            run_retention=RunRetentionPolicy(keep=1, sweep_interval=0.01),
        )

        async def fake_submit(request: DispatchRequest) -> None:
            await asyncio.sleep(0.08)
            await runner.stop()

        with (
            patch("abt.watch.worker.prune_run_results") as pruner,
            patch.object(runner._executor, "submit", side_effect=fake_submit),
        ):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert pruner.call_count >= 2
        assert queue.hygiene_sweep_calls == 1  # startup sweep only

    async def test_health_status_reports_last_sweep(self, tmp_path: Path) -> None:
        from abt.watch.worker import RunRetentionPolicy

        run_results = tmp_path / "target" / "run_results"
        run_results.mkdir(parents=True)
        for i in range(3):
            d = run_results / f"run_{i}"
            d.mkdir()
            stamp = time.time() - (i * 86400)
            os.utime(d, (stamp, stamp))

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(
            tmp_path,
            queue,
            hygiene_interval=3600.0,
            run_retention=RunRetentionPolicy(keep=1, sweep_interval=3600.0),
        )

        async def fake_submit(request: DispatchRequest) -> None:
            # The sweep runs off the loop now (asyncio.to_thread), so stopping the
            # worker on the next tick would cancel it mid-walk. Wait for the real
            # completion signal instead of racing a sleep against a thread.
            await runner._sweep_completed.wait()
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        _code, payload = runner.health_status()
        assert payload["run_results"]["removed"] == 2
        assert payload["run_results"]["kept"] == 1
        assert payload["run_results"]["last_sweep_ts"] is not None
        # The alertable pair, not just the deletion count.
        assert payload["run_results"]["total_bytes"] >= 0
        assert payload["run_results"]["budget_bytes"] is None

    async def test_sweep_reclaims_repos_from_surviving_runs(self, tmp_path: Path) -> None:
        """Where the gigabytes actually come from: a run young enough to keep still
        gives up its re-clonable checkout."""
        from abt.watch.worker import RunRetentionPolicy

        run_results = tmp_path / "target" / "run_results"
        keeper = run_results / "recent" / "repos" / "someorg___somerepo"
        keeper.mkdir(parents=True)
        (keeper / "big.bin").write_bytes(b"x" * 4096)
        (run_results / "recent" / "run.log").write_text("evidence", encoding="utf-8")

        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        runner = WorkerRunner(
            tmp_path,
            queue,
            hygiene_interval=3600.0,
            run_retention=RunRetentionPolicy(keep=10, reclaim_repos=True, sweep_interval=3600.0),
        )

        async def fake_submit(request: DispatchRequest) -> None:
            # The sweep runs off the loop now (asyncio.to_thread), so stopping the
            # worker on the next tick would cancel it mid-walk. Wait for the real
            # completion signal instead of racing a sleep against a thread.
            await runner._sweep_completed.wait()
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=fake_submit):
            await asyncio.wait_for(runner.run(), timeout=2.0)

        assert not (run_results / "recent" / "repos").exists()
        assert (run_results / "recent" / "run.log").exists()
        assert runner.health_status()[1]["run_results"]["repos_reclaimed"] == 1


class TestJobBoundaryReposReclaim:
    @pytest.fixture(autouse=True)
    def _isolated_workspace_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Same leak as TestWorkerRunResultsRetention: a prior test in the full suite
        # may leave AGENT_WORKSPACE_DIR set, which would redirect
        # resolve_agent_workspace_dir() away from tmp_path and make the reclaim
        # tests below silently operate on the wrong directory.
        monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    async def test_dispatch_completion_invokes_the_hook(self, tmp_path: Path) -> None:
        """t+0 rather than t+sweep_interval: with max_concurrent=5 and multi-minute
        dispatches, a timer alone lets several clones pile up between ticks."""
        from abt.watch.dispatcher import LocalExecutor

        seen = 0

        def hook() -> None:
            nonlocal seen
            seen += 1

        executor = LocalExecutor(tmp_path, on_dispatch_complete=hook)

        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(DispatchRequest.from_wire({"v": 1, "selector": "wf1"}))

        assert seen == 1

    async def test_hook_is_optional(self, tmp_path: Path) -> None:
        """Standalone `abt watch run` and every test construct LocalExecutor without
        a hook; that path must stay untouched."""
        from abt.watch.dispatcher import LocalExecutor

        executor = LocalExecutor(tmp_path)

        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(DispatchRequest.from_wire({"v": 1, "selector": "wf1"}))

    async def test_hook_runs_even_when_the_workflow_failed(self, tmp_path: Path) -> None:
        """A failed run's clone cache is just as re-clonable as a successful one's —
        and a crash loop is exactly when disk pressure bites hardest. The evidence
        (run.log, run_results.json) is what keep_failed protects, not the checkout."""
        from abt.watch.dispatcher import LocalExecutor

        seen = 0

        def hook() -> None:
            nonlocal seen
            seen += 1

        executor = LocalExecutor(tmp_path, retry_attempts=1, on_dispatch_complete=hook)

        with patch.object(executor, "_run_workflow", AsyncMock(side_effect=RuntimeError("boom"))):
            await executor._dispatch(DispatchRequest.from_wire({"v": 1, "selector": "wf1"}))

        assert seen == 1

    async def test_a_raising_hook_never_breaks_a_dispatch(self, tmp_path: Path) -> None:
        """Cleanup is best-effort by definition. A GC bug must not turn a successful
        agent run into a reported failure."""
        from abt.watch.dispatcher import LocalExecutor

        def boom() -> None:
            raise OSError("disk on fire")

        executor = LocalExecutor(tmp_path, on_dispatch_complete=boom)

        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(DispatchRequest.from_wire({"v": 1, "selector": "wf1"}))

        assert executor.stats()["ok"] == 1

    async def test_worker_wires_the_hook_only_when_reclaim_repos_is_on(self, tmp_path: Path) -> None:
        from abt.watch.worker import RunRetentionPolicy

        off = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(keep=5))
        assert off._executor._on_dispatch_complete is None

        on = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        assert on._executor._on_dispatch_complete is not None

    async def test_reclaim_run_repos_deletes_the_cache_but_keeps_the_evidence(self, tmp_path: Path) -> None:
        """The real behavior the wiring exists for: WorkerRunner._reclaim_run_repos
        must actually delete repos/ while leaving run.log and run_results.json
        (the evidence keep_failed protects) untouched."""
        from abt.watch.worker import RunRetentionPolicy

        run_dir = tmp_path / "target" / "run_results" / "dispatch_wf1_real123"
        repos = run_dir / "repos" / "org___repo"
        repos.mkdir(parents=True)
        (repos / "big.bin").write_bytes(b"x" * 4096)
        (run_dir / "run.log").write_text("kept", encoding="utf-8")
        (run_dir / "run_results.json").write_text("{}", encoding="utf-8")

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        await runner._reclaim_run_repos()

        assert not repos.exists()
        assert not (run_dir / "repos").exists()
        assert (run_dir / "run.log").read_text(encoding="utf-8") == "kept"
        assert (run_dir / "run_results.json").exists()

    async def test_reclaim_is_id_independent_of_the_dispatch_run_id(self, tmp_path: Path) -> None:
        """Regression guard: AbtRunner.ainvoke() mints its own invocation run_id
        (src/abt/runner/core.py) that shadows the dispatcher's run_id_context_scope,
        so the directory a dispatch actually wrote to is *not* reconstructible from
        the run_id the dispatcher started with. A run dir named after that
        invocation id (nothing like the dispatcher's `dispatch_<selector>_<hex>`)
        must still get its repos/ reclaimed — probing a single guessed path would
        silently reclaim nothing here, which is exactly the bug this guards against.
        """
        from abt.watch.worker import RunRetentionPolicy

        run_dir = tmp_path / "target" / "run_results" / "invoke_dispatch_deadbeef"
        repos = run_dir / "repos" / "org___repo"
        repos.mkdir(parents=True)
        (repos / "big.bin").write_bytes(b"x" * 4096)
        (run_dir / "run.log").write_text("kept", encoding="utf-8")
        (run_dir / "run_results.json").write_text("{}", encoding="utf-8")

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        await runner._reclaim_run_repos()

        assert not repos.exists()
        assert (run_dir / "run.log").read_text(encoding="utf-8") == "kept"
        assert (run_dir / "run_results.json").exists()

    async def test_reclaim_run_repos_skips_a_run_dir_still_registered_active(self, tmp_path: Path) -> None:
        """The in-flight guard: a run_dir registered via register_active_run_dir
        (e.g. a retry or handler still holding it open) must survive the reclaim
        even though the dispatch that triggered the hook has returned."""
        from abt.infra.io.workspace import register_active_run_dir, unregister_active_run_dir
        from abt.watch.worker import RunRetentionPolicy

        run_dir = tmp_path / "target" / "run_results" / "dispatch_wf1_active456"
        repos = run_dir / "repos" / "org___repo"
        repos.mkdir(parents=True)
        (repos / "big.bin").write_bytes(b"x" * 4096)

        register_active_run_dir(run_dir)
        try:
            runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
            await runner._reclaim_run_repos()
            assert repos.exists()
        finally:
            unregister_active_run_dir(run_dir)

    async def test_the_hook_is_awaited_by_the_dispatcher(self, tmp_path: Path) -> None:
        """The reclaim hook does its filesystem work in a worker thread, so it is
        a coroutine now. The dispatcher must actually await it — a fire-and-forget
        call would leave a coroutine never run (and the cache never reclaimed)."""
        from abt.watch.dispatcher import LocalExecutor

        seen = 0

        async def hook() -> None:
            nonlocal seen
            await asyncio.sleep(0)
            seen += 1

        executor = LocalExecutor(tmp_path, on_dispatch_complete=hook)

        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(DispatchRequest.from_wire({"v": 1, "selector": "wf1"}))

        assert seen == 1

    async def test_a_raising_async_hook_never_breaks_a_dispatch(self, tmp_path: Path) -> None:
        """Same best-effort contract as the sync hook, now that the awaited path can
        raise from inside the coroutine rather than from the call itself."""
        from abt.watch.dispatcher import LocalExecutor

        async def boom() -> None:
            raise OSError("disk on fire")

        executor = LocalExecutor(tmp_path, on_dispatch_complete=boom)

        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(DispatchRequest.from_wire({"v": 1, "selector": "wf1"}))

        assert executor.stats()["ok"] == 1

    async def test_reclaim_runs_off_the_event_loop(self, tmp_path: Path) -> None:
        """prune_run_results walks survivors and rmtrees gigabyte trees. Run
        inline it blocks the consume loop AND serve_health, which shares the loop —
        a multi-second walk is a liveness-probe timeout and a pod restart."""
        from abt.watch.worker import RunRetentionPolicy

        run_dir = tmp_path / "target" / "run_results" / "dispatch_wf1_thread"
        (run_dir / "repos").mkdir(parents=True)
        (run_dir / "run.log").write_text("kept", encoding="utf-8")

        loop_thread = threading.get_ident()
        seen_threads: list[int] = []
        real = prune_run_results

        def spy(*args: object, **kwargs: object) -> object:
            seen_threads.append(threading.get_ident())
            return real(*args, **kwargs)

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        with patch("abt.watch.worker.prune_run_results", side_effect=spy):
            await runner._reclaim_run_repos()

        assert seen_threads and all(tid != loop_thread for tid in seen_threads)

    async def test_the_local_import_does_not_shadow_the_patchable_symbol(self, tmp_path: Path) -> None:
        """_reclaim_run_repos must use the module-level prune_run_results, so
        patch("abt.watch.worker.prune_run_results") affects the hook; a local import would make any
        mock-based assertion vacuously pass.
        """
        from abt.watch.worker import RunRetentionPolicy

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        with patch("abt.watch.worker.prune_run_results") as pruner:
            pruner.return_value = RunPruneStats()
            await runner._reclaim_run_repos()

        pruner.assert_called_once()
        assert pruner.call_args.kwargs["measure_total_bytes"] is False

    async def test_the_hook_skips_while_a_sweep_holds_the_lock(self, tmp_path: Path) -> None:
        """The sweep and the job-boundary hook can now interleave and rmtree
        overlapping trees. The hook skips rather than queues — a running sweep with
        reclaim_repos on already covers every survivor the hook would touch, so
        waiting would only pin a thread to redo in-flight work, once per concurrent
        dispatch completion."""
        from abt.watch.worker import RunRetentionPolicy

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        with runner._retention_lock:
            with patch("abt.watch.worker.prune_run_results") as pruner:
                await runner._reclaim_run_repos()

        pruner.assert_not_called()

    async def test_the_sweep_and_the_hook_share_one_lock(self, tmp_path: Path) -> None:
        """The other direction: the periodic sweep must not start while the hook is
        mid-rmtree. Both entry points take the same lock, so holding it blocks the
        sweep instead of letting two rmtrees race over the same tree."""
        from abt.watch.worker import RunRetentionPolicy

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(keep=1))
        with runner._retention_lock:
            with patch("abt.watch.worker.prune_run_results") as pruner:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(runner._prune_run_results(), timeout=0.05)

        pruner.assert_not_called()

    async def test_the_lock_survives_cancelling_the_sweep_mid_rmtree(self, tmp_path: Path) -> None:
        """Shutdown cancels the retention task, but Python cannot interrupt the pool
        thread doing the rmtree — it keeps deleting. The lock therefore has to be held
        by that thread, not by the coroutine awaiting it: an asyncio.Lock releases on
        cancellation, and run()'s next move is drain(), whose finishing dispatches each
        fire the job-boundary hook straight into a tree that is actively vanishing.
        """
        from abt.watch.worker import RunRetentionPolicy

        in_sweep = threading.Event()
        may_finish = threading.Event()

        def _slow_prune(*_args: object, **_kwargs: object) -> RunPruneStats:
            in_sweep.set()
            may_finish.wait(timeout=5)
            return RunPruneStats()

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True, keep=1))
        with patch("abt.watch.worker.prune_run_results", _slow_prune):
            sweep = asyncio.create_task(runner._prune_run_results())
            await asyncio.to_thread(in_sweep.wait, 5)

            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep

            # The coroutine is gone; the thread is still inside the rmtree.
            assert runner._retention_lock.locked()
            with patch("abt.watch.worker.prune_run_results") as hook_pruner:
                await runner._reclaim_run_repos()
            hook_pruner.assert_not_called()

            may_finish.set()
            await asyncio.to_thread(runner._retention_lock.acquire)
            runner._retention_lock.release()

    async def test_health_reports_bytes_the_hook_reclaimed(self, tmp_path: Path) -> None:
        """_last_prune is only written by the periodic sweep, so /health and the
        run_results_pruned metric under-reported everything the job-boundary hook
        freed — which, with reclaim_repos on, is nearly all of it. The docs promise
        these numbers let an operator see retention working."""
        from abt.watch.worker import RunRetentionPolicy

        run_dir = tmp_path / "target" / "run_results" / "dispatch_wf1_visible"
        repos = run_dir / "repos" / "org___repo"
        repos.mkdir(parents=True)
        (repos / "big.bin").write_bytes(b"x" * 4096)

        runner = WorkerRunner(tmp_path, _FakeQueue([]), run_retention=RunRetentionPolicy(reclaim_repos=True))
        before = runner.health_status()[1]["run_results"]
        assert before["boundary_repos_reclaimed"] == 0

        await runner._reclaim_run_repos()

        after = runner.health_status()[1]["run_results"]
        assert after["boundary_repos_reclaimed"] == 1
        assert after["boundary_freed_bytes"] >= 4096


class TestServiceLogOwnership:
    """Every dispatching lifecycle owns ``abt.log``, so the CLI and SDK entry points behave alike."""

    @staticmethod
    def _runner(kind: str, tmp_path: Path):
        from abt.watch.runner import WatchRunner

        if kind == "worker":
            return WorkerRunner(tmp_path, _FakeQueue([]))
        return WatchRunner(tmp_path)

    @pytest.mark.parametrize("kind", ["worker", "watch"])
    async def test_run_owns_abt_log_while_serving_without_a_cli_wrapper(self, kind: str, tmp_path: Path) -> None:
        from abt.infra.cli_logging import file_capture_active

        runner = self._runner(kind, tmp_path)
        seen: list[bool] = []

        async def serve() -> None:
            seen.append(file_capture_active(tmp_path))

        with patch.object(runner, "_serve", serve):
            await runner.run()

        assert seen == [True]
        assert not file_capture_active(tmp_path)

    @pytest.mark.parametrize("kind", ["worker", "watch"])
    async def test_run_keeps_the_log_an_enclosing_cli_capture_owns(self, kind: str, tmp_path: Path) -> None:
        import logging

        from abt.infra.cli_logging import cli_file_log_capture

        runner = self._runner(kind, tmp_path)

        async def serve() -> None:
            logging.getLogger("abt.watch").warning("from-the-service")

        with cli_file_log_capture(tmp_path):
            logging.getLogger("abt.watch").warning("from-the-cli")
            with patch.object(runner, "_serve", serve):
                await runner.run()

        text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
        assert "from-the-cli" in text
        assert "from-the-service" in text


class TestWorkerInvokeRequests:
    """``kind: agent`` requests (the invoke API) run through the same executor as workflow dispatches."""

    _WIRE = {"v": 1, "kind": "agent", "agent": "pub", "run_id": "r1", "input": "hello"}

    async def test_an_agent_request_runs_the_invocation_not_a_workflow_dispatch(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        queue = _FakeQueue([])
        queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        runner = WorkerRunner(Path("/tmp"), queue)

        with (
            patch("abt.watch.worker.execute_invocation", new_callable=AsyncMock) as execute,
            patch.object(runner._executor, "_run_workflow", new_callable=AsyncMock) as run_workflow,
        ):
            await runner._process_wire("e1", self._WIRE)
            await runner._executor.drain()

        run_workflow.assert_not_called()
        execute.assert_awaited_once()
        request = execute.await_args.args[2]
        assert (request.kind, request.selector, request.run_id, request.input_text) == ("agent", "pub", "r1", "hello")
        assert runner._executor.stats()["ok"] == 1
        await queue.client.aclose()

    async def test_a_malformed_agent_request_is_skipped(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]))

        with patch.object(runner._executor, "submit", new_callable=AsyncMock) as submit:
            await runner._process_wire("e1", {"v": 1, "kind": "agent", "agent": "pub"})

        submit.assert_not_called()

    def test_the_invoke_api_requires_a_token_unless_explicitly_waived(self) -> None:
        with pytest.raises(ValueError, match="bearer token"):
            InvokeApiConfig()
        InvokeApiConfig(token="tok")
        InvokeApiConfig(allow_unauthenticated=True)

    @pytest.mark.parametrize("bad", [{"max_queue_lag": 0}, {"run_ttl_seconds": 0}])
    def test_invoke_api_limits_must_be_positive(self, bad: dict) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            InvokeApiConfig(token="tok", **bad)

    def test_the_invoke_api_requires_a_port(self) -> None:
        with pytest.raises(ValueError, match="health_port"):
            WorkerRunner(Path("/tmp"), _FakeQueue([]), invoke_api=InvokeApiConfig(token="tok"))

    async def test_a_server_that_cannot_start_stops_the_worker_before_it_consumes_anything(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A taken port is reported by the server's start() (covered in test_watch_invoke); it must reach the caller."""
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch import http_app

        async def cannot_bind(self: Any) -> None:
            raise RuntimeError("could not start the HTTP server on port 9")

        monkeypatch.setattr(http_app.AsgiServer, "start", cannot_bind)
        queue = _FakeQueue([{"v": 1, "selector": "wf1"}])
        queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        runner = WorkerRunner(Path("/tmp"), queue, health_port=9, invoke_api=InvokeApiConfig(token="t"))
        submitted: list[DispatchRequest] = []

        async def submit(request: DispatchRequest) -> None:
            submitted.append(request)

        with (
            patch.object(runner._executor, "submit", side_effect=submit),
            pytest.raises(RuntimeError, match="could not start the HTTP server"),
        ):
            await asyncio.wait_for(runner.run(), timeout=10)

        assert submitted == []
        await queue.client.aclose()

    async def test_the_api_stays_up_until_in_flight_runs_have_drained(self) -> None:
        """Callers poll a draining pod for the run it is finishing: the HTTP side may only stop after drain()."""
        import fakeredis.aioredis as fakeredis_aioredis

        queue = _FakeQueue([])
        queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        runner = WorkerRunner(Path("/tmp"), queue, health_port=0, invoke_api=InvokeApiConfig(token="t"))
        runner._invoker.ensure_ready = AsyncMock()  # no project to compile here
        order: list[str] = []
        real_drain, real_stop_api = runner._executor.drain, runner._stop_api

        async def drain() -> None:
            order.append("drain")
            await real_drain()

        async def stop_api() -> None:
            order.append("stop_api")
            await real_stop_api()

        runner._executor.drain = drain  # type: ignore[method-assign]  # spy on the real call order
        runner._stop_api = stop_api  # type: ignore[method-assign]
        task = asyncio.create_task(runner.run())
        while runner._http is None or not runner._http.started:
            await asyncio.sleep(0.01)

        await runner.stop()
        await asyncio.wait_for(task, timeout=30)

        assert order == ["drain", "stop_api"]
        await queue.client.aclose()

    def test_health_reports_whether_the_invoke_api_can_run_agents(self) -> None:
        plain = WorkerRunner(Path("/tmp"), _FakeQueue([]))
        api = WorkerRunner(Path("/tmp"), _FakeQueue([]), health_port=8080, invoke_api=InvokeApiConfig(token="t"))

        assert "invoke_ready" not in plain.health_status()[1]
        assert api.health_status()[1]["invoke_ready"] is False
        api._invoker._tool = object()  # type: ignore[assignment]  # what a successful compile leaves behind
        assert api.health_status()[1]["invoke_ready"] is True

    async def test_an_overdue_entry_is_kept_unless_its_run_was_started_and_then_lost(self) -> None:
        """Waiting for a worker (a backlog) and being executed are both fine; only start-then-lost is poison."""
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch.run_store import RedisRunStore

        queue = _FakeQueue([])
        queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        runner = WorkerRunner(Path("/tmp"), queue)
        store = RedisRunStore(queue.client)
        waiting, _ = await store.create("pub", "a", None)
        executing, _ = await store.create("pub", "b", None)
        await store.claim(executing, "w1", agent="pub")
        lost, _ = await store.create("pub", "c", None)
        await store.claim(lost, "w2", agent="pub")
        await store.release_lease(lost, "w2")  # started, then its worker died and the lease lapsed
        finished, _ = await store.create("pub", "d", None)
        await store.claim(finished, "w3", agent="pub")
        await store.finish(finished, ok=True, output="x", tokens_in=0, tokens_out=0, error=None)
        wire = lambda run_id: {"v": 1, "kind": "agent", "agent": "pub", "run_id": run_id, "input": "x"}  # noqa: E731

        assert [await runner._invoke_run_is_live(wire(r)) for r in (waiting, executing, lost, finished)] == [
            True,
            True,
            False,
            False,
        ]
        assert await runner._invoke_run_is_live({"v": 1, "selector": "wf"}) is False  # a workflow dispatch

        for run_id in (waiting, executing, lost):
            await runner._fail_dead_lettered_run(wire(run_id))
        await runner._fail_dead_lettered_run({"v": 1, "selector": "wf"})  # not ours: ignored

        assert [(await store.get(r))["status"] for r in (waiting, executing, lost)] == ["queued", "running", "failed"]
        assert "abandoned" in (await store.get(lost))["error"]
        await queue.client.aclose()

    async def test_a_dead_lettered_run_with_vars_is_failed_like_any_other(self) -> None:
        """The wire kind of a vars request differs from a plain one; the poison-entry handling must cover both."""
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch.run_store import RedisRunStore

        queue = _FakeQueue([])
        queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        runner = WorkerRunner(Path("/tmp"), queue)
        store = RedisRunStore(queue.client)
        lost, _ = await store.create("pub", "c", None, template_vars={"customer": "Ada"})
        await store.claim(lost, "w2", agent="pub")
        await store.release_lease(lost, "w2")
        wire = {"v": 1, "kind": "agent_vars", "agent": "pub", "run_id": lost, "input": "c", "vars": {"customer": "Ada"}}

        assert await runner._invoke_run_is_live(wire) is False
        await runner._fail_dead_lettered_run(wire)

        assert (await store.get(lost))["status"] == "failed"
        await queue.client.aclose()

    async def test_a_lease_check_that_errors_keeps_the_entry_rather_than_dead_lettering_a_live_run(self) -> None:
        queue = _FakeQueue([])
        queue.client = AsyncMock()
        queue.client.exists.side_effect = ConnectionError("redis blip")
        runner = WorkerRunner(Path("/tmp"), queue)

        assert await runner._invoke_run_is_live({"kind": "agent", "run_id": "r1"}) is True

    def test_readiness_waits_for_the_project_to_compile(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]), health_port=8080, invoke_api=InvokeApiConfig(token="t"))
        runner._running = True

        assert runner.readiness()[0] == 503
        runner._invoker._tool = object()  # type: ignore[assignment]  # what a successful compile leaves behind
        assert runner.readiness()[0] == 200

    def test_readiness_reports_the_served_revision_and_why_the_live_one_is_not_served(self) -> None:
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]), health_port=8080, invoke_api=InvokeApiConfig(token="t"))
        runner._running = True
        runner._invoker._tool = object()  # type: ignore[assignment]
        runner._invoker._revision = "abc123"

        assert runner.readiness() == (
            200,
            {"ready": True, "invoke_ready": True, "running": True, "invoke_revision": "abc123"},
        )

        runner._invoker._refresh_failure = (runner._invoker._root_target(), 0.0, RuntimeError("compile failed"))
        status, body = runner.readiness()

        assert (status, body["invoke_refresh_error"]) == (200, "RuntimeError")

    def test_a_failed_live_compile_reports_its_class_not_the_source_it_echoed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A parser error quotes the line it failed on, and /ready and /health are unauthenticated."""

        class _CompileError(Exception):
            pass

        secret = "".join(
            ("api_token: ", "ghp_", "0123456789abcdefghijABCDEF")
        )  # joined: no token-shaped literal in source
        runner = WorkerRunner(Path("/tmp"), _FakeQueue([]), health_port=8080, invoke_api=InvokeApiConfig(token="t"))
        runner._running = True
        invoker = runner._invoker
        invoker._tool = object()  # type: ignore[assignment]
        invoker._revision = "abc123"
        invoker._serving_target = Path("/checkouts/rev1")
        monkeypatch.setattr(invoker, "_root_target", lambda: Path("/checkouts/rev2"))

        async def compile_fails() -> None:
            raise _CompileError(f"while scanning a plain scalar, found {secret}")

        monkeypatch.setattr(invoker, "_compile", compile_fails)
        asyncio.run(invoker._refresh_if_repointed())

        for _, body in (runner.readiness(), runner.health_status()):
            assert body["invoke_refresh_error"] == "_CompileError"
            assert secret not in json.dumps(body)

    async def test_serving_without_acks_late_warns_that_a_crash_loses_runs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        for acks_late, expect_warning in ((False, True), (True, False)):
            queue = _FakeQueue([])
            queue.acks_late = acks_late
            queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
            runner = WorkerRunner(Path("/tmp"), queue, health_port=0, invoke_api=InvokeApiConfig(token="t"))
            runner._invoker.ensure_ready = AsyncMock()  # no project to compile here
            caplog.clear()

            with caplog.at_level(logging.WARNING, logger="abt.watch.worker"):
                await runner._start_api()
            try:
                assert any("without --acks-late" in r.message for r in caplog.records) is expect_warning
            finally:
                await runner._stop_api()
                await queue.client.aclose()

    async def test_the_consume_loop_claims_only_as_many_entries_as_there_are_free_slots(self) -> None:
        seen: dict[str, Any] = {}

        class _RecordingQueue(_FakeQueue):
            async def consume(self, stop_flag: asyncio.Event, **kw: Any):
                seen["batch_size"] = kw["batch_size"]
                async for item in super().consume(stop_flag):
                    yield item

        runner = WorkerRunner(Path("/tmp"), _RecordingQueue([{"v": 1, "selector": "wf1"}]), max_concurrent=3)

        async def submit(request: DispatchRequest) -> None:
            await runner.stop()

        with patch.object(runner._executor, "submit", side_effect=submit):
            await asyncio.wait_for(runner.run(), timeout=5.0)

        assert seen["batch_size"]() == runner._executor.available_slots == 3

    def test_the_run_ttl_comes_from_the_invoke_api_config(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        queue = _FakeQueue([])
        queue.client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        with_api = WorkerRunner(
            Path("/tmp"),
            queue,
            health_port=8080,
            invoke_api=InvokeApiConfig(token="t", run_ttl_seconds=600),
        )
        without_api = WorkerRunner(Path("/tmp"), queue)

        assert with_api._store()._ttl == 600
        assert without_api._store()._ttl == DEFAULT_RUN_TTL_SECONDS


class TestLongRunUnderAcksLate:
    """A successful run longer than ``--reclaim-idle-seconds`` is neither re-run nor dead-lettered."""

    async def test_long_run_is_not_reclaimed_or_dead_lettered(self, tmp_path: Path) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch.dispatcher import LocalExecutor
        from abt.watch.queue import RedisQueue

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            queue = RedisQueue(
                "redis://x",
                consumer_name="w1",
                acks_late=True,
                max_deliveries=2,
                reclaim_idle_seconds=0.15,
                completed_ttl_seconds=60,
            )
        runs: list[str] = []

        async def slow_run(self, resolved_vars, *, workflow_name, thread_id=None):
            runs.append(workflow_name)
            await asyncio.sleep(0.9)  # six reclaim windows, more than max_deliveries sweeps
            return False

        await queue.publish({"v": 1, "selector": "long-job", "vars": {}, "dedup_key": "k1", "event": {}})
        with patch.object(LocalExecutor, "_run_workflow", slow_run):
            runner = WorkerRunner(tmp_path, queue, hygiene_interval=0.05, shutdown_timeout=5)
            task = asyncio.create_task(runner.run())
            await asyncio.sleep(1.4)
            dlq_depth = await queue.dlq_depth()
            pending = (await queue.client.xpending("abt:dispatch", "workers"))["pending"]
            await runner.stop()
            await asyncio.wait_for(task, timeout=5)
            await queue.close()

        assert runs == ["long-job"]
        assert dlq_depth == 0
        assert pending == 0  # acked once the run finished
