"""Unit tests for the :mod:`abt.watch` subsystem (dispatcher, runner, models, slack source)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from abt.integrations._resilience import IntegrationError
from abt.watch.dispatcher import InMemoryDeduper, LocalExecutor
from abt.watch.models import DispatchRequest, TriggerConfig, TriggerEvent, event_thread_key
from abt.watch.runner import WatchRunner


def _request_from_event(
    event: TriggerEvent, *, workflow_name: str = "wf1", trigger_config: TriggerConfig | None = None
) -> DispatchRequest:
    """Build the DispatchRequest WatchRunner._stream_source would build for this event."""
    trigger_config = trigger_config or TriggerConfig()
    dedup_key = f"{workflow_name}:{event.source_type}:{event.scope_id}:{event.thread_id}:{event.event_id or ''}"
    resolved_vars = event.resolve_vars(trigger_config.vars) if trigger_config.vars else {}
    return DispatchRequest(
        selector=workflow_name, vars=resolved_vars, dedup_key=dedup_key, event=dataclasses.asdict(event)
    )


# ---------------------------------------------------------------------------
# InMemoryDeduper — dedup now lives on the trigger plane, before a
# DispatchRequest is even built (see WatchRunner._stream_source).
# ---------------------------------------------------------------------------


class TestInMemoryDeduper:
    """Deduplication behaviour of InMemoryDeduper."""

    async def test_dedup_within_cooldown(self) -> None:
        """Same key claimed twice within cooldown: second claim fails."""
        deduper = InMemoryDeduper(cooldown_seconds=10.0)
        assert await deduper.claim("slack:C1:ts1") is not None
        assert await deduper.claim("slack:C1:ts1") is None

    async def test_dedup_allows_after_cooldown(self) -> None:
        """Same key after cooldown expires: claim succeeds again."""
        deduper = InMemoryDeduper(cooldown_seconds=0.05)
        assert await deduper.claim("slack:C1:ts1") is not None
        await asyncio.sleep(0.06)
        assert await deduper.claim("slack:C1:ts1") is not None

    async def test_dedup_different_keys_not_deduped(self) -> None:
        """Different keys never collide."""
        deduper = InMemoryDeduper(cooldown_seconds=10.0)
        assert await deduper.claim("slack:C1:ts1") is not None
        assert await deduper.claim("slack:C2:ts2") is not None

    async def test_release_only_drops_the_callers_own_claim(self) -> None:
        """A stalls past the cooldown, B claims the key, A's late release must not delete B's claim."""
        deduper = InMemoryDeduper(cooldown_seconds=0.05)
        token_a = await deduper.claim("k")
        await asyncio.sleep(0.06)
        token_b = await deduper.claim("k")
        assert token_a is not None and token_b is not None and token_a != token_b

        await deduper.release("k", token_a)
        assert await deduper.claim("k") is None  # B's claim survived

        await deduper.release("k", token_b)
        assert await deduper.claim("k") is not None

    async def test_cleanup_removes_expired(self) -> None:
        """_cleanup removes entries older than 3x cooldown."""
        deduper = InMemoryDeduper(cooldown_seconds=1.0)
        old_time = time.time() - 10.0  # well beyond 3x cooldown
        deduper._recent["slack:C1:old_ts"] = (old_time, "t1")
        deduper._recent["slack:C2:new_ts"] = (time.time(), "t2")

        deduper._cleanup(time.time())

        assert "slack:C1:old_ts" not in deduper._recent
        assert "slack:C2:new_ts" in deduper._recent


# ---------------------------------------------------------------------------
# LocalExecutor — the in-process Sink for standalone `abt watch run` / `abt watch consume`
# ---------------------------------------------------------------------------


class TestLocalExecutorSubmitDrain:
    async def test_drain_waits_for_tasks(self) -> None:
        """drain() waits for all in-flight dispatch tasks to complete."""
        executor = LocalExecutor(Path("/tmp"), max_concurrent=5)
        completed = []

        async def slow_dispatch(*args: Any, **kwargs: Any) -> None:
            await asyncio.sleep(0.05)
            completed.append(True)

        with patch.object(executor, "_dispatch", side_effect=slow_dispatch):
            request = DispatchRequest(selector="wf1", dedup_key="slack:C1:drain_test")
            await executor.submit(request)
            # Task should be in flight
            assert len(executor._active_tasks) == 1
            await executor.drain()
            assert len(completed) == 1

    async def test_submit_blocks_once_concurrency_slots_are_full(self) -> None:
        """Regression: submit() must apply backpressure, not create an unbounded
        pile of tasks. Draining a large queue backlog (worker mode) reads
        messages far faster than they dispatch — without blocking here, each read
        creates a full asyncio.Task immediately, uncapped by max_concurrent."""
        executor = LocalExecutor(Path("/tmp"), max_concurrent=1)
        release_first = asyncio.Event()

        async def slow_dispatch(*args: Any, **kwargs: Any) -> None:
            await release_first.wait()

        with patch.object(executor, "_dispatch", side_effect=slow_dispatch):
            request = DispatchRequest(selector="wf1", dedup_key="slack:C1:1")
            await executor.submit(request)  # takes the one slot
            assert len(executor._active_tasks) == 1

            second_submit = asyncio.ensure_future(executor.submit(DispatchRequest(selector="wf2", dedup_key="k2")))
            await asyncio.sleep(0.05)
            assert not second_submit.done()  # blocked: no free slot yet
            assert len(executor._active_tasks) == 1  # second task not even created yet

            release_first.set()
            await asyncio.wait_for(second_submit, timeout=2.0)
            assert len(executor._active_tasks) == 1  # first released its slot, second now holds it

            release_first.set()  # already set, but harmless; unblock the second dispatch too
            await executor.drain()

    async def test_submit_releases_slot_after_failed_dispatch(self) -> None:
        """A dispatch that fails must still free its semaphore slot for the next submit()."""
        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, retry_attempts=1)

        async def boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("dispatch blew up")

        with patch.object(executor, "_run_workflow", side_effect=boom):
            await executor.submit(DispatchRequest(selector="wf1"))
            await executor.drain()
            # Slot must be free again — a second submit() must not hang.
            await asyncio.wait_for(executor.submit(DispatchRequest(selector="wf2")), timeout=2.0)
            await executor.drain()
        stats = executor.stats()
        assert stats["failed"] == 2  # both submits used the mocked always-raising _run_workflow
        assert stats["dispatched"] == 2


class TestLocalExecutorCapacity:
    async def test_available_slots_follow_running_dispatches(self) -> None:
        release = asyncio.Event()
        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)

        async def hold(*_a: Any, **_k: Any) -> bool:
            await release.wait()
            return False

        assert executor.available_slots == 2
        with patch.object(executor, "_run_workflow", side_effect=hold):
            await executor.submit(DispatchRequest(selector="a"))
            assert executor.available_slots == 1
            await executor.submit(DispatchRequest(selector="b"))
            assert executor.available_slots == 0

            release.set()
            await executor.drain()

        assert executor.available_slots == 2

    async def test_a_failed_dispatch_still_frees_its_slot(self) -> None:
        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, retry_attempts=1)

        async def boom(*_a: Any, **_k: Any) -> bool:
            raise RuntimeError("dispatch blew up")

        with patch.object(executor, "_run_workflow", side_effect=boom):
            await executor.submit(DispatchRequest(selector="a"))
            await executor.drain()

        assert executor.available_slots == 1


class TestLocalExecutorAgentRequests:
    async def test_an_agent_request_without_an_invoke_runner_fails_loudly(self) -> None:
        executor = LocalExecutor(Path("/tmp"), max_concurrent=1)

        await executor.submit(DispatchRequest(selector="pub", kind="agent", run_id="r1", input_text="hi"))
        await executor.drain()

        assert executor.stats()["failed"] == 1

    async def test_a_deferred_invoke_is_neither_acked_nor_marked_done_nor_failed(self) -> None:
        """Another worker is executing it: the entry stays pending so it is reclaimed if that worker dies."""
        from abt.watch.dispatcher import RunDeferred

        queue = MagicMock(acks_late=True)
        queue.is_completed = AsyncMock(return_value=False)
        queue.mark_completed = AsyncMock()
        queue.ack = AsyncMock()

        async def invoke_runner(request: DispatchRequest) -> None:
            raise RunDeferred(request.run_id)

        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, invoke_runner=invoke_runner, queue=queue)

        await executor.submit(
            DispatchRequest(selector="pub", kind="agent", run_id="r1", input_text="hi", dedup_key="r1", entry_id="1-0")
        )
        await executor.drain()

        queue.ack.assert_not_awaited()
        queue.mark_completed.assert_not_awaited()
        assert executor.stats()["failed"] == 0

    async def test_the_invoke_runner_replaces_the_workflow_dispatch(self) -> None:
        seen: list[DispatchRequest] = []

        async def invoke_runner(request: DispatchRequest) -> None:
            seen.append(request)

        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, invoke_runner=invoke_runner)
        request = DispatchRequest(selector="pub", kind="agent", run_id="r1", input_text="hi")

        with patch.object(executor, "_run_workflow", new_callable=AsyncMock) as run_workflow:
            await executor.submit(request)
            await executor.drain()

        assert seen == [request]
        run_workflow.assert_not_called()
        assert executor.stats()["ok"] == 1


class TestLocalExecutorRunWorkflow:
    """_run_workflow builds runner args and respects AbtRunnerResult.success."""

    async def test_run_workflow_omits_no_progress_flag(self) -> None:
        """--no-progress is CLI-only; the programmatic runner rejects it, so it must not be passed."""
        executor = LocalExecutor(Path("/tmp"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await executor._run_workflow({}, workflow_name="wf1")

        args = mock_runner.ainvoke.call_args.args[0]
        assert "--no-progress" not in args
        assert args[:4] == ["dispatch", "-s", "wf1", "--ephemeral"]

    async def test_run_workflow_checkpoints_under_event_thread_key(self) -> None:
        """A threaded event checkpoints under its own key — never forced ephemeral.

        Forcing --ephemeral overrode every persistent backend (abt.yaml or
        ABT_CHECKPOINT_BACKEND), so a deployed watcher could not remember a
        thread across events no matter how it was configured.
        """
        executor = LocalExecutor(Path("/tmp"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await executor._run_workflow({}, workflow_name="wf1", thread_id="slack:C1:ts1")

        args = mock_runner.ainvoke.call_args.args[0]
        assert "--ephemeral" not in args
        assert args[:5] == ["dispatch", "-s", "wf1", "--thread-id", "slack:C1:ts1"]

    async def test_dispatch_forwards_the_events_thread_key(self) -> None:
        """End-to-end through submit(): _dispatch derives the key off the event dict
        and hands it down — the wiring the two tests around it assume exists."""
        executor = LocalExecutor(Path("/tmp"))
        event = TriggerEvent(source_type="slack", event_type="thread_reply", scope_id="C1", thread_id="ts1")
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(
                return_value=MagicMock(success=True, exception=None, result=MagicMock(warning=""))
            )
            await executor.submit(_request_from_event(event))
            await executor.drain()

        args = mock_runner.ainvoke.call_args.args[0]
        assert args[args.index("--thread-id") + 1] == "slack:C1:ts1"
        assert "--ephemeral" not in args

    async def test_run_workflow_stays_ephemeral_without_thread_key(self) -> None:
        """A threadless event (cron tick) keeps --ephemeral: a persistent backend
        with nothing to key on raises CheckpointConfigError."""
        executor = LocalExecutor(Path("/tmp"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await executor._run_workflow({}, workflow_name="wf1", thread_id=None)

        args = mock_runner.ainvoke.call_args.args[0]
        assert "--thread-id" not in args
        assert "--ephemeral" in args

    async def test_run_workflow_raises_on_unsuccessful_result(self) -> None:
        """ainvoke returns success=False instead of raising — _run_workflow must surface it."""
        executor = LocalExecutor(Path("/tmp"))
        boom = ValueError("unrecognized arguments: --no-progress")
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(return_value=MagicMock(success=False, exception=boom))
            with pytest.raises(ValueError, match="unrecognized arguments"):
                await executor._run_workflow({}, workflow_name="wf1")

    async def test_run_workflow_passes_vars(self) -> None:
        """resolved_vars are forwarded as a JSON --vars argument."""
        executor = LocalExecutor(Path("/tmp"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await executor._run_workflow({"k": "v"}, workflow_name="wf1")

        args = mock_runner.ainvoke.call_args.args[0]
        assert "--vars" in args
        assert '{"k": "v"}' in args

    @pytest.mark.parametrize("active", [object(), None])
    async def test_run_workflow_propagates_active_profile(self, active: object) -> None:
        """Regression: dispatch must inherit the process-active profile (None -> disk fallback).

        Without this, inline/SDK deployments with no profiles.yaml crash on every
        dispatch with FileNotFoundError.
        """
        executor = LocalExecutor(Path("/tmp"))
        with (
            patch("abt.runner.AbtRunner") as mock_runner_cls,
            patch("abt.profiles._context.active_profile_or_none", return_value=active),
        ):
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await executor._run_workflow({}, workflow_name="wf1")

        assert mock_runner_cls.call_args.kwargs["profile"] is active

    async def test_run_workflow_uses_the_selected_target_and_profiles_dir(self) -> None:
        """`abt watch run/consume --target prod --profiles-dir x` must dispatch against prod, not the default."""
        from abt.watch.runner import ProfileSelection

        executor = LocalExecutor(Path("/tmp"), profile=ProfileSelection(target="prod", profiles_dir="/cfg"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner_cls.return_value.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await executor._run_workflow({}, workflow_name="wf1")

        kwargs = mock_runner_cls.call_args.kwargs
        assert (kwargs["target"], kwargs["profiles_dir"]) == ("prod", "/cfg")

    async def test_built_worker_dispatches_with_the_selected_profile(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch.builders import build_worker_runner
        from abt.watch.runner import ProfileSelection

        selection = ProfileSelection(target="prod", profiles_dir="/cfg", publish_env=False)
        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            worker = build_worker_runner(Path("/tmp"), "redis://x:6379", profile=selection)
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner_cls.return_value.ainvoke = AsyncMock(return_value=MagicMock(success=True, exception=None))
            await worker._executor._run_workflow({}, workflow_name="wf1")

        assert mock_runner_cls.call_args.kwargs["target"] == "prod"
        assert mock_runner_cls.call_args.kwargs["profiles_dir"] == "/cfg"

    async def test_run_workflow_returns_true_when_paused_for_approval(self) -> None:
        executor = LocalExecutor(Path("/tmp"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(
                return_value=MagicMock(success=True, exception=None, result=MagicMock(warning="paused"))
            )
            assert await executor._run_workflow({}, workflow_name="wf1") is True

    async def test_run_workflow_returns_false_on_real_completion(self) -> None:
        executor = LocalExecutor(Path("/tmp"))
        with patch("abt.runner.AbtRunner") as mock_runner_cls:
            mock_runner = mock_runner_cls.return_value
            mock_runner.ainvoke = AsyncMock(
                return_value=MagicMock(success=True, exception=None, result=MagicMock(warning=""))
            )
            assert await executor._run_workflow({}, workflow_name="wf1") is False


class TestLocalExecutorThreadLocking:
    """Dispatches sharing a checkpoint thread_id must not run concurrently.

    Before --thread-id existed every run was forced --ephemeral, so two events
    on the same conversation never touched shared checkpoint state at once.
    Now that a persistent backend can be keyed on thread_id, two events with
    the same thread_id (e.g. Jira firing both a status-changed and an
    assignee-changed event for one issue in the same poll) must be serialized.
    """

    async def _run_two(self, thread_ids: tuple[str | None, str | None]) -> list[str]:
        order: list[str] = []

        async def fake_run_workflow(vars_: dict[str, str], *, workflow_name: str, thread_id: str | None = None) -> bool:
            order.append(f"start:{thread_id}")
            await asyncio.sleep(0.02)
            order.append(f"end:{thread_id}")
            return False

        executor = LocalExecutor(Path("/tmp"), max_concurrent=5)
        executor._run_workflow = fake_run_workflow
        events = [
            TriggerEvent(source_type="jira", event_type="status_changed", scope_id=tid, thread_id=tid, event_id=str(i))
            if tid
            else TriggerEvent(source_type="cron", event_type="scheduled", scope_id="nightly", event_id=str(i))
            for i, tid in enumerate(thread_ids)
        ]
        await asyncio.gather(*(executor.submit(_request_from_event(e)) for e in events))
        await executor.drain()
        return order

    async def test_same_thread_id_is_serialized(self) -> None:
        order = await self._run_two(("PROJ-1", "PROJ-1"))
        key = "jira:PROJ-1:PROJ-1"
        # The second dispatch must not start until the first has ended.
        assert order == [f"start:{key}", f"end:{key}", f"start:{key}", f"end:{key}"]

    async def test_different_thread_ids_still_run_concurrently(self) -> None:
        order = await self._run_two(("PROJ-1", "PROJ-2"))
        # Both starts happen before either end: unrelated threads aren't
        # serialized against each other.
        assert set(order[:2]) == {"start:jira:PROJ-1:PROJ-1", "start:jira:PROJ-2:PROJ-2"}

    async def test_threadless_events_are_not_serialized_against_each_other(self) -> None:
        order = await self._run_two((None, None))
        assert order[:2] == ["start:None", "start:None"]


class TestLocalExecutorCorrelationId:
    """LocalExecutor binds a shared run_id + rich context around each dispatch."""

    def _make_request(self) -> DispatchRequest:
        event = TriggerEvent(
            source_type="slack", event_type="reaction_added", scope_id="C1", thread_id="ts1", text="ok"
        )
        return _request_from_event(event, workflow_name="wf1")

    async def test_dispatch_binds_run_id_visible_to_run_workflow(self) -> None:
        """A run_id is bound for the duration of the dispatch and reachable downstream."""
        from abt.infra.run_identity import get_run_id

        executor = LocalExecutor(Path("/tmp"))
        seen: dict[str, str | None] = {}

        async def fake_run(*_a: Any, **_k: Any) -> None:
            seen["run_id"] = get_run_id()

        with patch.object(executor, "_run_workflow", side_effect=fake_run):
            await executor._dispatch(self._make_request())

        assert seen["run_id"] is not None
        assert seen["run_id"].startswith("dispatch_wf1_")
        # Scope is cleared once the dispatch returns.
        assert get_run_id() is None

    async def test_dispatch_binds_rich_context(self) -> None:
        """Structlog contextvars carry workflow/source/event/thread for grepping."""
        import structlog

        executor = LocalExecutor(Path("/tmp"))
        captured: dict[str, Any] = {}

        async def fake_run(*_a: Any, **_k: Any) -> None:
            captured.update(structlog.contextvars.get_contextvars())

        with patch.object(executor, "_run_workflow", side_effect=fake_run):
            await executor._dispatch(self._make_request())

        assert captured["workflow"] == "wf1"
        assert captured["source_type"] == "slack"
        assert captured["event_type"] == "reaction_added"
        assert captured["scope_id"] == "C1"
        assert captured["thread_id"] == "ts1"


class TestLocalExecutorMetrics:
    """Dispatch counters + [WATCH_METRIC] emission for observability."""

    def _make_request(self) -> DispatchRequest:
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")
        return _request_from_event(event, workflow_name="wf1")

    async def test_stats_count_ok_and_failed(self) -> None:
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1)

        async def ok(*_a: Any, **_k: Any) -> None:
            return None

        async def boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("nope")

        with patch.object(executor, "_run_workflow", side_effect=ok):
            await executor._dispatch(self._make_request())
        with patch.object(executor, "_run_workflow", side_effect=boom):
            await executor._dispatch(self._make_request())

        stats = executor.stats()
        assert stats["dispatched"] == 2
        assert stats["ok"] == 1
        assert stats["failed"] == 1
        assert stats["in_flight"] == 0

    async def test_emits_watch_metric_line(self, caplog: pytest.LogCaptureFixture) -> None:
        executor = LocalExecutor(Path("/tmp"))
        with (
            caplog.at_level(logging.INFO, logger="abt.watch.metrics"),
            patch.object(executor, "_run_workflow", AsyncMock(return_value=False)),
        ):
            await executor._dispatch(self._make_request())
        metrics = [r.getMessage() for r in caplog.records if "[WATCH_METRIC]" in r.getMessage()]
        assert any('"event":"dispatch_completed"' in m and '"outcome":"ok"' in m for m in metrics)


class TestLocalExecutorRetry:
    """Configurable in-process retry around _run_workflow (transient failures, worker survives)."""

    def test_rejects_retry_attempts_below_one(self) -> None:
        """Fail fast at construction, not with tenacity's ValueError deep inside a dispatch."""
        with pytest.raises(ValueError, match="retry_attempts must be >= 1"):
            LocalExecutor(Path("/tmp"), retry_attempts=0)

    def _make_request(self) -> DispatchRequest:
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")
        return _request_from_event(event, workflow_name="wf1")

    async def test_succeeds_after_transient_failures(self) -> None:
        executor = LocalExecutor(Path("/tmp"), retry_attempts=3)
        calls = 0

        async def flaky(*_a: Any, **_k: Any) -> None:
            nonlocal calls
            calls += 1
            if calls < 3:
                try:
                    raise IntegrationError("timed out", retryable=True)
                except IntegrationError as exc:
                    raise RuntimeError("workflow failed") from exc

        with (
            patch.object(executor, "_run_workflow", side_effect=flaky),
            patch("abt.watch.dispatcher._RETRY_BASE_DELAY_SECONDS", 0.01),
        ):
            await executor._dispatch(self._make_request())

        assert calls == 3
        assert executor.stats()["ok"] == 1
        assert executor.stats()["failed"] == 0

    async def test_gives_up_after_configured_attempts(self) -> None:
        executor = LocalExecutor(Path("/tmp"), retry_attempts=2)
        calls = 0

        async def always_fails(*_a: Any, **_k: Any) -> None:
            nonlocal calls
            calls += 1
            raise IntegrationError("rate limited", retryable=True)

        with (
            patch.object(executor, "_run_workflow", side_effect=always_fails),
            patch("abt.watch.dispatcher._RETRY_BASE_DELAY_SECONDS", 0.01),
        ):
            await executor._dispatch(self._make_request())

        assert calls == 2  # exactly retry_attempts, not more
        assert executor.stats()["failed"] == 1

    async def test_unmarked_workflow_errors_are_not_retried(self) -> None:
        """A plain workflow exception is deterministic: re-running repeats its side effects."""
        executor = LocalExecutor(Path("/tmp"), retry_attempts=3)
        calls = 0

        async def always_fails(*_a: Any, **_k: Any) -> None:
            nonlocal calls
            calls += 1
            raise RuntimeError("permanent")

        with patch.object(executor, "_run_workflow", side_effect=always_fails):
            await executor._dispatch(self._make_request())

        assert calls == 1

    @pytest.mark.parametrize(
        "exc",
        [TimeoutError("read timed out"), ConnectionResetError("reset by peer")],
        ids=["timeout", "connection"],
    )
    async def test_raw_transient_errors_are_retried(self, exc: Exception) -> None:
        executor = LocalExecutor(Path("/tmp"), retry_attempts=3)
        calls = 0

        async def flaky(*_a: Any, **_k: Any) -> None:
            nonlocal calls
            calls += 1
            if calls < 3:
                try:
                    raise exc
                except Exception as inner:
                    raise RuntimeError("workflow failed") from inner

        with (
            patch.object(executor, "_run_workflow", side_effect=flaky),
            patch("abt.watch.dispatcher._RETRY_BASE_DELAY_SECONDS", 0.01),
        ):
            await executor._dispatch(self._make_request())

        assert calls == 3
        assert executor.stats()["ok"] == 1

    async def test_acks_late_leaves_retries_to_queue_redelivery(self) -> None:
        queue = MagicMock(acks_late=True)
        queue.is_completed = AsyncMock(return_value=False)
        executor = LocalExecutor(Path("/tmp"), retry_attempts=3, queue=queue)
        calls = 0

        async def always_fails(*_a: Any, **_k: Any) -> None:
            nonlocal calls
            calls += 1
            raise IntegrationError("rate limited", retryable=True)

        with patch.object(executor, "_run_workflow", side_effect=always_fails):
            await executor._dispatch(self._make_request())

        assert calls == 1
        queue.ack.assert_not_called()


class TestLocalExecutorDispatchLogging:
    async def test_dispatch_log_names_var_keys_not_values(self, caplog: pytest.LogCaptureFixture) -> None:
        """Trigger vars carry event payloads (message text, emails) — log only their keys."""
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1)
        request = DispatchRequest(selector="wf1", vars={"text": "s3cr3t-payload"}, dedup_key="k")
        with (
            caplog.at_level(logging.INFO, logger="abt.watch.dispatcher"),
            patch.object(executor, "_run_workflow", AsyncMock(return_value=False)),
        ):
            await executor._dispatch(request)
        assert "s3cr3t-payload" not in caplog.text
        assert "['text']" in caplog.text


class TestLocalExecutorOnComplete:
    """DispatchRequest.on_complete (e.g. clearing a Slack progress indicator) must run
    exactly once per dispatch, unconditionally — success, failure, or duplicate-skip."""

    def _make_request(self, *, on_complete: Any = None) -> DispatchRequest:
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")
        base = _request_from_event(event, workflow_name="wf1")
        return dataclasses.replace(base, on_complete=on_complete)

    async def test_fires_on_success(self) -> None:
        executor = LocalExecutor(Path("/tmp"))
        finish = AsyncMock()
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request(on_complete=finish))
        finish.assert_awaited_once()

    async def test_fires_on_failure(self) -> None:
        """A failed turn still needs its progress UX cleared — must not be skipped
        just because the workflow raised."""
        executor = LocalExecutor(Path("/tmp"))
        finish = AsyncMock()

        async def boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("nope")

        with patch.object(executor, "_run_workflow", side_effect=boom):
            await executor._dispatch(self._make_request(on_complete=finish))
        finish.assert_awaited_once()

    async def test_not_called_when_absent(self) -> None:
        """The common case (no Slack trigger, or one with progress disabled) must not
        even attempt to call anything — on_complete defaults to None."""
        executor = LocalExecutor(Path("/tmp"))
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request(on_complete=None))
        # No assertion needed beyond "did not raise" — absence of a callable must be a no-op.

    async def test_failing_hook_does_not_flip_outcome_to_failed(self) -> None:
        """Fail-open: a broken on_complete (e.g. Slack API down) must not turn a
        successful dispatch into a reported failure."""
        executor = LocalExecutor(Path("/tmp"))
        finish = AsyncMock(side_effect=RuntimeError("slack is down"))
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request(on_complete=finish))
        assert executor.stats()["ok"] == 1
        assert executor.stats()["failed"] == 0

    async def test_fires_once_per_dispatch(self) -> None:
        executor = LocalExecutor(Path("/tmp"))
        finish = AsyncMock()
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request(on_complete=finish))
        assert finish.await_count == 1


class TestLocalExecutorAcksLate:
    """LocalExecutor's ack/completed-marker sequencing when the queue has acks_late=True.

    A queue=None (or acks_late=False) executor must never touch these code
    paths at all — covered implicitly by every other LocalExecutor test above,
    none of which pass a queue.
    """

    def _make_request(self, dedup_key: str = "wf1:slack:C1:ts1") -> DispatchRequest:
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")
        request = _request_from_event(event, workflow_name="wf1")
        return dataclasses.replace(request, dedup_key=dedup_key, entry_id="1-0")

    def _make_queue(self, *, completed: bool = False) -> MagicMock:
        queue = MagicMock()
        queue.acks_late = True
        queue.is_completed = AsyncMock(return_value=completed)
        queue.mark_completed = AsyncMock()
        queue.ack = AsyncMock()
        return queue

    async def test_success_marks_completed_then_acks(self) -> None:
        queue = self._make_queue()
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request())

        queue.mark_completed.assert_awaited_once_with("wf1:slack:C1:ts1")
        queue.ack.assert_awaited_once_with("1-0")

    async def test_failure_does_not_ack(self) -> None:
        """Deliberately no ack on failure — leaves the entry pending for reclaim_pending()."""
        queue = self._make_queue()
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)

        async def boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("nope")

        with patch.object(executor, "_run_workflow", side_effect=boom):
            await executor._dispatch(self._make_request())

        queue.mark_completed.assert_not_awaited()
        queue.ack.assert_not_awaited()

    async def test_redelivered_duplicate_skips_rerun_and_acks(self) -> None:
        """is_completed()=True means an earlier attempt already finished (crash before ack)."""
        queue = self._make_queue(completed=True)
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        run_workflow = AsyncMock()
        with patch.object(executor, "_run_workflow", run_workflow):
            await executor._dispatch(self._make_request())

        run_workflow.assert_not_awaited()
        queue.mark_completed.assert_not_awaited()  # already completed by the earlier attempt
        queue.ack.assert_awaited_once_with("1-0")

    async def test_queue_none_skips_ack_sequence_entirely(self) -> None:
        """Default path (queue=None): no acks_late attribute access, no Redis round-trips."""
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1)
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request())  # must not raise (no queue.acks_late lookup)
        assert executor.stats()["ok"] == 1

    async def test_ack_failure_after_success_does_not_flip_outcome_to_failed(self) -> None:
        """A transient ack() RPC failure must not overwrite a real success: the workflow
        already ran, so stats/metrics must still report it as ok, not failed."""
        queue = self._make_queue()
        queue.ack = AsyncMock(side_effect=RuntimeError("redis blip"))
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request())  # must not raise

        queue.mark_completed.assert_awaited_once_with("wf1:slack:C1:ts1")
        assert executor.stats()["ok"] == 1
        assert executor.stats()["failed"] == 0

    async def test_ack_failure_after_duplicate_skip_does_not_flip_outcome_to_failed(self) -> None:
        queue = self._make_queue(completed=True)
        queue.ack = AsyncMock(side_effect=RuntimeError("redis blip"))
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        run_workflow = AsyncMock()
        with patch.object(executor, "_run_workflow", run_workflow):
            await executor._dispatch(self._make_request())  # must not raise

        run_workflow.assert_not_awaited()
        assert executor.stats()["failed"] == 0

    async def test_paused_for_approval_acks_but_does_not_mark_completed(self) -> None:
        """A HITL-paused run returns success=True (not an exception) — it's a clean
        dispatch, not a finished business outcome. Marking it completed would let a
        legitimate later redispatch sharing this dedup_key (e.g. a cron/Slack trigger
        polling the same approval thread) get silently skipped as a duplicate."""
        queue = self._make_queue()
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=True)):
            await executor._dispatch(self._make_request())

        queue.mark_completed.assert_not_awaited()
        queue.ack.assert_awaited_once_with("1-0")
        assert executor.stats()["ok"] == 1

    async def test_is_completed_failure_fails_open_and_still_runs(self) -> None:
        """A marker-lookup blip must not block a legitimate run — same fail-open
        philosophy as RedisDeduper.claim()."""
        queue = self._make_queue()
        queue.is_completed = AsyncMock(side_effect=RuntimeError("redis blip"))
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        run_workflow = AsyncMock(return_value=False)
        with patch.object(executor, "_run_workflow", run_workflow):
            await executor._dispatch(self._make_request())  # must not raise

        run_workflow.assert_awaited_once()
        assert executor.stats()["ok"] == 1
        assert executor.stats()["failed"] == 0

    async def test_mark_completed_failure_does_not_flip_outcome_to_failed(self) -> None:
        """The workflow already succeeded — a marker-write blip must not turn that
        into a reported failure (it would otherwise also skip the ack, since ack
        lives in the same try/except, redelivering a job that already finished)."""
        queue = self._make_queue()
        queue.mark_completed = AsyncMock(side_effect=RuntimeError("redis blip"))
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1, queue=queue)
        with patch.object(executor, "_run_workflow", AsyncMock(return_value=False)):
            await executor._dispatch(self._make_request())  # must not raise

        assert executor.stats()["ok"] == 1
        assert executor.stats()["failed"] == 0
        queue.ack.assert_awaited_once_with("1-0")


class TestLocalExecutorInFlightTracking:
    """acks_late self-reclaim guard: a worker must never resubmit an entry it is
    still dispatching, even if that dispatch has run past --reclaim-idle-seconds."""

    def _make_request(self) -> DispatchRequest:
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")
        request = _request_from_event(event, workflow_name="wf1")
        return dataclasses.replace(request, entry_id="1-0")

    async def test_entry_is_in_flight_while_dispatch_runs_then_cleared(self) -> None:
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(*_a: Any, **_k: Any) -> None:
            started.set()
            await release.wait()

        with patch.object(executor, "_run_workflow", side_effect=slow):
            assert executor.is_in_flight("1-0") is False
            await executor.submit(self._make_request())
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert executor.is_in_flight("1-0") is True

            release.set()
            await asyncio.wait_for(_drain(executor), timeout=1.0)
        assert executor.is_in_flight("1-0") is False

    async def test_none_entry_id_is_never_in_flight(self) -> None:
        executor = LocalExecutor(Path("/tmp"), retry_attempts=1)
        assert executor.is_in_flight(None) is False


async def _drain(executor: LocalExecutor) -> None:
    while executor.stats()["in_flight"] > 0:
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# WatchRunner
# ---------------------------------------------------------------------------


class TestWatchRunnerLoadTriggers:
    """Tests for WatchRunner._load_triggers.

    Parses ``workflows/*.yaml`` + standalone ``triggers/*.yaml`` and skips compile entirely.
    """

    def _make_trigger_ref(self, *, ref: str | None, vars: dict[str, Any] | None = None) -> MagicMock | None:
        if ref is None:
            return None
        trigger_ref = MagicMock()
        trigger_ref.ref = ref
        trigger_ref.vars = vars or {}
        return trigger_ref

    def _make_trigger_resource(
        self,
        *,
        name: str,
        type: str = "slack",
        config: dict[str, Any] | None = None,
    ) -> MagicMock:
        tr = MagicMock()
        tr.name = name
        tr.type = type
        tr.credentials_ns = ""
        tr.config = config or {}
        tr.filter = {}
        tr.enabled = True
        return tr

    def _make_workflow(
        self, *, trigger: str | None, trigger_vars: dict[str, Any] | None = None, tags: tuple[str, ...] = ()
    ) -> MagicMock:
        workflow = MagicMock()
        workflow.tags = tags
        workflow.trigger = self._make_trigger_ref(ref=trigger, vars=trigger_vars)
        return workflow

    async def _run_default_path(
        self,
        runner: WatchRunner,
        nodes: dict[str, Any],
        triggers: dict[str, Any],
        *,
        workflows: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Drive the default (document) path with mocked ``AgentDiscovery``/``discover_triggers``/
        ``discover_workflows``."""
        mock_discovery = MagicMock()
        mock_discovery.discover.return_value = nodes
        with (
            patch(
                "abt.project.ProjectContext.from_root",
                return_value=MagicMock(
                    agents_dir=Path("/tmp/project/agents"), triggers_dir=Path("/tmp/project/triggers")
                ),
            ),
            patch("abt.artifacts.discovery.AgentDiscovery", return_value=mock_discovery),
            patch("abt.triggers.discover_triggers", return_value=triggers),
            patch("abt.sources.discover_sources", return_value={}),
            patch("abt.sources.apply_abt_yaml_source_overrides", side_effect=lambda sources, _root: sources),
            patch("abt.artifacts.prompts.discover_prompt_markdown_files", return_value={}),
            patch("abt.exposures.discover_exposures", return_value={}),
            patch("abt.workflows.discover_workflows", return_value=workflows or {}),
            patch("abt.project.clear_abt_yaml_cache", MagicMock()),
        ):
            return await runner._load_triggers()

    async def test_load_triggers_filters_by_selector(self) -> None:
        """Only workflows matching the selector list are returned."""
        workflows = {
            "alert_wf": self._make_workflow(trigger="slack_alerts"),
            "other_wf": self._make_workflow(trigger="slack_alerts"),
        }
        triggers = {"slack_alerts": self._make_trigger_resource(name="slack_alerts")}
        runner = WatchRunner(Path("/tmp/project"), entrypoint_selectors=["alert_wf"])
        result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert "alert_wf" in result
        assert "other_wf" not in result

    async def test_load_triggers_filters_by_tags(self) -> None:
        """Tag filter uses AND semantics: all tags must be present."""
        workflows = {
            "tagged_wf": self._make_workflow(tags=("prod", "alerts"), trigger="slack_alerts"),
            "partial_wf": self._make_workflow(tags=("prod",), trigger="slack_alerts"),
        }
        triggers = {"slack_alerts": self._make_trigger_resource(name="slack_alerts")}
        runner = WatchRunner(Path("/tmp/project"), tag_filter=["prod", "alerts"])
        result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert "tagged_wf" in result
        assert "partial_wf" not in result

    async def test_load_triggers_filters_workflows_by_their_own_tags(self) -> None:
        """``--tags`` selects workflow entrypoints by the workflow file's ``tags:`` (AND semantics)."""
        workflows = {
            "infra_workflow": self._make_workflow(trigger="tick", tags=("team:infra", "prod")),
            "platform_workflow": self._make_workflow(trigger="tick", tags=("team:platform",)),
        }
        triggers = {"tick": self._make_trigger_resource(name="tick", type="cron")}
        runner = WatchRunner(Path("/tmp/project"), tag_filter=["team:infra"])
        result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert set(result) == {"infra_workflow"}

    async def test_load_triggers_skips_workflows_without_trigger(self) -> None:
        """Workflows without a ``trigger:`` ref are skipped."""
        workflows = {
            "has_trigger": self._make_workflow(trigger="slack_alerts"),
            "no_trigger": self._make_workflow(trigger=None),
        }
        triggers = {"slack_alerts": self._make_trigger_resource(name="slack_alerts")}
        runner = WatchRunner(Path("/tmp/project"))
        result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert "has_trigger" in result
        assert "no_trigger" not in result

    async def test_load_triggers_includes_workflow_triggers(self) -> None:
        """``abt watch`` fires workflow dispatch — a ``workflows/*.yaml`` ``trigger:`` ref
        is discovered and armed."""
        workflows = {"workflow_wf": self._make_workflow(trigger="workflow_trigger")}
        triggers = {"workflow_trigger": self._make_trigger_resource(name="workflow_trigger")}
        runner = WatchRunner(Path("/tmp/project"))
        result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert set(result) == {"workflow_wf"}

    async def test_load_triggers_resolves_workflow_trigger_vars(self) -> None:
        """A workflow's ``trigger:`` ref is a ``ResourceRef`` just like an agent's, so
        its bound ``vars:`` must reach ``TriggerConfig.vars`` — not be dropped to ``{}``."""
        workflows = {
            "support_ticket": self._make_workflow(
                trigger="support_event", trigger_vars={"issue_key": "{{ event.issue_key }}"}
            )
        }
        triggers = {"support_event": self._make_trigger_resource(name="support_event")}
        runner = WatchRunner(Path("/tmp/project"))
        result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert result["support_ticket"].vars == {"issue_key": "{{ event.issue_key }}"}

    async def test_load_triggers_workflow_without_trigger_is_skipped(self) -> None:
        workflows = {"no_trigger_flow": self._make_workflow(trigger=None)}
        runner = WatchRunner(Path("/tmp/project"))
        result = await self._run_default_path(runner, {}, {}, workflows=workflows)

        assert result is not None
        assert "no_trigger_flow" not in result

    async def test_load_triggers_workflow_trigger_ref_must_resolve(self) -> None:
        """A workflow ``trigger:`` naming a ``triggers/*.yaml`` resource that doesn't exist is
        skipped, same as an agent's dangling ref."""
        workflows = {"dangling_flow": self._make_workflow(trigger="does_not_exist")}
        runner = WatchRunner(Path("/tmp/project"))
        result = await self._run_default_path(runner, {}, {}, workflows=workflows)

        assert result is not None
        assert "dangling_flow" not in result

    async def test_load_triggers_passes_source_prompt_exposure_names_to_discover_workflows(self) -> None:
        """Regression: a workflow's edges may reference source/prompt/exposure nodes (not just
        agents) since the workflow-node model — the watch/trigger-plane discovery path must pass
        the same ``known_sources``/``known_prompts``/``known_exposures`` sets that the compile
        path already passes to ``discover_workflows``/``validate_workflow``, or every such edge
        raises a spurious ``ManifestError: edge references unknown agent`` and silently drops all
        workflow triggers for that reconcile."""
        runner = WatchRunner(Path("/tmp/project"))
        mock_discovery = MagicMock()
        mock_discovery.discover.return_value = {}
        mock_discover_workflows = MagicMock(return_value={})
        with (
            patch(
                "abt.project.ProjectContext.from_root",
                return_value=MagicMock(
                    agents_dir=Path("/tmp/project/agents"), triggers_dir=Path("/tmp/project/triggers")
                ),
            ),
            patch("abt.artifacts.discovery.AgentDiscovery", return_value=mock_discovery),
            patch("abt.triggers.discover_triggers", return_value={}),
            patch("abt.sources.discover_sources", return_value={"my_source": MagicMock()}),
            patch("abt.sources.apply_abt_yaml_source_overrides", side_effect=lambda sources, _root: sources),
            patch("abt.artifacts.prompts.discover_prompt_markdown_files", return_value={"my_prompt": MagicMock()}),
            patch("abt.exposures.discover_exposures", return_value={"my_exposure": MagicMock()}),
            patch("abt.workflows.discover_workflows", mock_discover_workflows),
            patch("abt.project.clear_abt_yaml_cache", MagicMock()),
        ):
            await runner._load_triggers()

        kwargs = mock_discover_workflows.call_args.kwargs
        assert kwargs["known_sources"] == {"my_source"}
        assert kwargs["known_prompts"] == {"my_prompt"}
        assert kwargs["known_exposures"] == {"my_exposure"}

    async def test_load_triggers_malformed_workflows_yaml_degrades_to_no_triggers(self) -> None:
        """A ``discover_workflows`` failure (e.g. a malformed ``workflows/*.yaml``) degrades to
        "no workflow triggers this reconcile" instead of failing trigger discovery outright."""
        from abt.exceptions import ManifestError

        triggers = {"workflow_trigger": self._make_trigger_resource(name="workflow_trigger")}
        mock_discovery = MagicMock()
        mock_discovery.discover.return_value = {}
        runner = WatchRunner(Path("/tmp/project"))
        with (
            patch(
                "abt.project.ProjectContext.from_root",
                return_value=MagicMock(
                    agents_dir=Path("/tmp/project/agents"), triggers_dir=Path("/tmp/project/triggers")
                ),
            ),
            patch("abt.artifacts.discovery.AgentDiscovery", return_value=mock_discovery),
            patch("abt.triggers.discover_triggers", return_value=triggers),
            patch("abt.sources.discover_sources", return_value={}),
            patch("abt.sources.apply_abt_yaml_source_overrides", side_effect=lambda sources, _root: sources),
            patch("abt.artifacts.prompts.discover_prompt_markdown_files", return_value={}),
            patch("abt.exposures.discover_exposures", return_value={}),
            patch("abt.workflows.discover_workflows", side_effect=ManifestError("bad workflows/*.yaml", code="E_X")),
            patch("abt.project.clear_abt_yaml_cache", MagicMock()),
        ):
            result = await runner._load_triggers()

        assert result == {}

    async def test_load_triggers_skips_disabled_and_logs_count(self, caplog: pytest.LogCaptureFixture) -> None:
        """``enabled: false`` triggers (the default) never arm a source, and the
        skip count is logged so a dormant trigger is never a silent mystery."""
        workflows = {
            "armed_wf": self._make_workflow(trigger="armed_trigger"),
            "dormant_wf": self._make_workflow(trigger="dormant_trigger"),
        }
        armed_tr = self._make_trigger_resource(name="armed_trigger")
        dormant_tr = self._make_trigger_resource(name="dormant_trigger")
        dormant_tr.enabled = False
        triggers = {"armed_trigger": armed_tr, "dormant_trigger": dormant_tr}
        runner = WatchRunner(Path("/tmp/project"))
        with caplog.at_level(logging.INFO, logger="abt.watch.runner"):
            result = await self._run_default_path(runner, {}, triggers, workflows=workflows)

        assert result is not None
        assert "armed_wf" in result
        assert "dormant_wf" not in result
        assert "1 trigger(s) skipped (enabled: false)" in caplog.text

    async def test_load_triggers_default_path_skips_compile(self) -> None:
        """The default (trigger-plane) path resolves triggers from disk without compiling.

        This is the whole point: no compile means no external context (GitHub /
        Confluence) fetch on the trigger plane.
        """
        workflows = {"wf": self._make_workflow(trigger="slack_alerts")}
        triggers = {"slack_alerts": self._make_trigger_resource(name="slack_alerts")}
        runner = WatchRunner(Path("/tmp/project"))
        mock_compile = MagicMock()
        mock_discovery = MagicMock()
        mock_discovery.discover.return_value = {}
        with (
            patch(
                "abt.project.ProjectContext.from_root",
                return_value=MagicMock(agents_dir=Path("/tmp/wf/agents"), triggers_dir=Path("/tmp/wf/triggers")),
            ),
            patch("abt.artifacts.discovery.AgentDiscovery", return_value=mock_discovery),
            patch("abt.triggers.discover_triggers", return_value=triggers),
            patch("abt.sources.discover_sources", return_value={}),
            patch("abt.sources.apply_abt_yaml_source_overrides", side_effect=lambda sources, _root: sources),
            patch("abt.artifacts.prompts.discover_prompt_markdown_files", return_value={}),
            patch("abt.exposures.discover_exposures", return_value={}),
            patch("abt.workflows.discover_workflows", return_value=workflows),
            patch("abt.artifacts.compile_manifest", mock_compile, create=True),
            patch("abt.project.clear_abt_yaml_cache", MagicMock()),
        ):
            result = await runner._load_triggers()

        assert result is not None
        assert "wf" in result
        mock_compile.assert_not_called()

    async def test_load_triggers_publishes_the_selected_target(self) -> None:
        from abt.watch.runner import ProfileSelection

        mock_load_profile = MagicMock()
        runner = WatchRunner(Path("/tmp/project"), profile=ProfileSelection(target="prod", profiles_dir="cfg"))
        with (
            patch("abt.profiles.load_profile", mock_load_profile),
            patch.object(runner, "_load_triggers_via_documents", AsyncMock(return_value={})),
        ):
            await runner._load_triggers()

        assert mock_load_profile.call_args.kwargs["target"] == "prod"
        assert mock_load_profile.call_args.kwargs["profiles_dir"] == "cfg"

    async def test_load_triggers_skips_publish_when_caller_opted_out(self) -> None:
        from abt.watch.runner import ProfileSelection

        mock_load_profile = MagicMock()
        runner = WatchRunner(Path("/tmp/project"), profile=ProfileSelection(publish_env=False))
        with (
            patch("abt.profiles.load_profile", mock_load_profile),
            patch.object(runner, "_load_triggers_via_documents", AsyncMock(return_value={})),
        ):
            await runner._load_triggers()

        mock_load_profile.assert_not_called()


class TestWatchRunnerConfigHash:
    """Tests for WatchRunner._config_hash stability."""

    def test_config_hash_changes_on_different_config(self) -> None:
        """Different trigger configs produce different hashes."""
        trigger_a = TriggerConfig(type="slack", config={"channel_ids": ["C1"]})
        trigger_b = TriggerConfig(type="slack", config={"channel_ids": ["C2"]})
        assert WatchRunner._config_hash(trigger_a) != WatchRunner._config_hash(trigger_b)

    def test_config_hash_stable_for_same_config(self) -> None:
        """Same trigger config always produces the same hash."""
        trigger = TriggerConfig(
            type="slack",
            credentials="slack_creds",
            config={"channel_ids": ["C1", "C2"]},
            filter={"ignore_bots": True},
            vars={"channel": "{{ event.scope_id }}"},
        )
        hash1 = WatchRunner._config_hash(trigger)
        hash2 = WatchRunner._config_hash(trigger)
        assert hash1 == hash2


# ---------------------------------------------------------------------------
# SlackBoltEventSource (filter logic only — no actual Slack SDK dependency)
# ---------------------------------------------------------------------------


class TestSlackBoltEventSourceClean:
    """Tests for SlackBoltEventSource._clean — dropping unresolved env_var(...) placeholders."""

    def test_drops_unresolved_env_var_placeholder(self) -> None:
        from abt.watch.sources.slack import SlackBoltEventSource

        assert SlackBoltEventSource._clean("{{ env_var('SLACK_BOT_TOKEN') }}") == ""

    def test_drops_placeholder_with_leading_whitespace(self) -> None:
        from abt.watch.sources.slack import SlackBoltEventSource

        assert SlackBoltEventSource._clean("  {{ env_var('SLACK_BOT_TOKEN') }}") == ""

    def test_keeps_literal_value_starting_with_braces(self) -> None:
        from abt.watch.sources.slack import SlackBoltEventSource

        assert SlackBoltEventSource._clean("{{not-a-template}}") == "{{not-a-template}}"

    def test_keeps_resolved_token(self) -> None:
        from abt.watch.sources.slack import SlackBoltEventSource

        assert SlackBoltEventSource._clean("xoxb-real-token") == "xoxb-real-token"


class TestSlackBoltEventSourceFilter:
    """Tests for the SlackBoltEventSource._process_event filter logic.

    We instantiate the source with mocked slack_sdk imports so these tests
    do not require the slack_sdk package to be installed.
    """

    def _make_source(
        self,
        *,
        ignore_bots: bool | dict[str, Any] = True,
        ignore_humans: bool | dict[str, Any] = False,
        ignore_users: list[str] | None = None,
        require_mention: bool = False,
        require_mention_in_thread_only: bool = False,
        channel_ids: list[str] | None = None,
        bot_user_id: str | None = "U_BOT",
    ) -> Any:
        """Create a SlackBoltEventSource with mocked internals."""
        trigger = TriggerConfig(
            type="slack",
            config={
                "channel_ids": channel_ids or [],
                "events": ["message", "thread_reply"],
            },
            filter={
                "ignore_bots": ignore_bots,
                "ignore_humans": ignore_humans,
                "ignore_users": ignore_users or [],
                "require_mention": require_mention,
                "require_mention_in_thread_only": require_mention_in_thread_only,
            },
        )
        # Import the class but avoid executing any slack_sdk logic during __init__
        from abt.watch.sources.slack import SlackBoltEventSource

        source = SlackBoltEventSource(trigger, credentials={})
        source._bot_user_id = bot_user_id
        source._running = True
        return source

    async def test_passes_filter_ignores_bots(self) -> None:
        """Bot messages are filtered out when ignore_bots=True."""
        source = self._make_source(ignore_bots=True)
        event = {"channel": "C1", "bot_id": "B123", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignores_bot_subtype(self) -> None:
        """Messages with subtype=bot_message are filtered."""
        source = self._make_source(ignore_bots=True)
        event = {"channel": "C1", "subtype": "bot_message", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignores_non_content_subtypes(self) -> None:
        """message_deleted/message_changed etc. carry no real message ts and must
        not be dispatched — conversations.replies would 404 forever on them."""
        source = self._make_source(ignore_bots=True)
        event = {
            "channel": "C1",
            "subtype": "message_deleted",
            "ts": "1234.5678",
            "deleted_ts": "1111.1111",
        }

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignores_non_content_subtypes_in_private_channels(self) -> None:
        """Private channels (groups) send group_topic/group_name/etc. instead of
        the channel_* variants — these must be dropped too, not just the public
        channel spelling."""
        source = self._make_source(ignore_bots=True)
        event = {
            "channel": "C1",
            "subtype": "group_topic",
            "ts": "1234.5678",
        }

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignores_self(self) -> None:
        """Messages from our own bot_user_id are filtered."""
        source = self._make_source(ignore_bots=True, bot_user_id="U_BOT")
        event = {"channel": "C1", "user": "U_BOT", "text": "my own echo", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignores_humans(self) -> None:
        """Human messages are filtered out when ignore_humans=True."""
        source = self._make_source(ignore_bots=False, ignore_humans=True)
        event = {"channel": "C1", "user": "U_HUMAN", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignore_humans_allows_bot_message(self) -> None:
        """Bot-originated messages still pass when ignore_humans=True."""
        source = self._make_source(ignore_bots=False, ignore_humans=True)
        event = {"channel": "C1", "bot_id": "B123", "text": "alert fired", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    async def test_passes_filter_ignore_humans_allows_own_bot_user_message(self) -> None:
        """Messages posted as our own bot_user_id (no bot_id/subtype) still count
        as bot-originated — some integrations post through the bot user directly."""
        source = self._make_source(ignore_bots=False, ignore_humans=True, bot_user_id="U_BOT")
        event = {"channel": "C1", "user": "U_BOT", "text": "alert fired", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    async def test_scoped_ignore_humans_drops_message_not_thread_reply(self) -> None:
        """ignore_humans: {events: [message]} drops a human top-level message..."""
        source = self._make_source(ignore_bots=False, ignore_humans={"events": ["message"]})
        event = {"channel": "C1", "user": "U_HUMAN", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_scoped_ignore_humans_allows_unscoped_event_type(self) -> None:
        """...but not a human thread_reply, since it's not in the scoped events list."""
        source = self._make_source(ignore_bots=False, ignore_humans={"events": ["message"]})
        event = {
            "channel": "C1",
            "user": "U_HUMAN",
            "text": "hi",
            "ts": "1234.5679",
            "thread_ts": "1234.0000",
        }

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    async def test_passes_filter_ignores_specific_user(self) -> None:
        """Messages from a user_id in ignore_users are filtered out."""
        source = self._make_source(ignore_bots=False, ignore_users=["U_MAINTAINER"])
        event = {"channel": "C1", "user": "U_MAINTAINER", "text": "I know this already", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_ignore_users_allows_other_users(self) -> None:
        """ignore_users only filters the listed IDs, not everyone."""
        source = self._make_source(ignore_bots=False, ignore_users=["U_MAINTAINER"])
        event = {"channel": "C1", "user": "U_OTHER", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    async def test_passes_filter_ignore_users_empty_list_passes_any(self) -> None:
        """Empty/omitted ignore_users = no restriction."""
        source = self._make_source(ignore_bots=False, ignore_users=[])
        event = {"channel": "C1", "user": "U_ANYONE", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    async def test_passes_filter_ignore_users_overrides_require_mention(self) -> None:
        """ignore_users drops the event even if it mentions the bot."""
        source = self._make_source(
            ignore_bots=False, ignore_users=["U_MAINTAINER"], require_mention=True, bot_user_id="U_BOT"
        )
        event = {
            "channel": "C1",
            "user": "U_MAINTAINER",
            "text": "<@U_BOT> help me",
            "ts": "1234.5678",
        }

        await source._process_event(event, event_type_hint="message")
        assert source._queue.empty()

    async def test_ignore_users_null_misconfiguration_passes_through(self) -> None:
        """filter.ignore_users: null (YAML misconfiguration) logs a warning and is ignored."""
        source = self._make_source(ignore_bots=False)
        source._filter = {**source._filter, "ignore_users": None}
        source._ignore_users, source._ignore_users_scoped = source._resolve_ignore_users()
        event = {"channel": "C1", "user": "U_ANYONE", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    async def test_ignore_users_string_misconfiguration_passes_through(self) -> None:
        """filter.ignore_users as a bare string (YAML misconfiguration) logs a warning and is ignored."""
        source = self._make_source(ignore_bots=False)
        source._filter = {**source._filter, "ignore_users": "U_MAINTAINER"}
        source._ignore_users, source._ignore_users_scoped = source._resolve_ignore_users()
        event = {"channel": "C1", "user": "U_MAINTAINER", "text": "hi", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()

    def test_ignore_bots_and_ignore_humans_both_true_raises(self) -> None:
        """Both flags true would drop every message — reject at construction
        time instead of silently building a trigger that can never fire."""
        with pytest.raises(ValueError, match="ignore_bots.*ignore_humans"):
            self._make_source(ignore_bots=True, ignore_humans=True)

    def test_ignore_humans_alone_raises_with_default_ignore_bots(self) -> None:
        """ignore_bots defaults to True, so setting only ignore_humans=True
        hits the same all-messages-dropped footgun and must raise too."""
        with pytest.raises(ValueError, match="ignore_bots.*ignore_humans"):
            self._make_source(ignore_humans=True)

    async def test_passes_filter_require_mention(self) -> None:
        """When require_mention=True, only messages with @bot pass — gates
        every event (top-level and thread reply alike). Unchanged, backward
        -compatible behavior for existing configs."""
        source = self._make_source(require_mention=True, bot_user_id="U_BOT")

        # Top-level message without mention -> dropped.
        event_no_mention = {"channel": "C1", "user": "U_HUMAN", "text": "just talking", "ts": "1.0"}
        await source._process_event(event_no_mention, event_type_hint="message")
        assert source._queue.empty()

        # Top-level message with mention -> passes.
        event_with_mention = {
            "channel": "C1",
            "user": "U_HUMAN",
            "text": "hey <@U_BOT> do something",
            "ts": "2.0",
        }
        await source._process_event(event_with_mention, event_type_hint="message")
        assert not source._queue.empty()
        queued_event = source._queue.get_nowait()
        assert queued_event.source_type == "slack"
        assert queued_event.text == "hey <@U_BOT> do something"

        # Thread reply without mention is also dropped -> require_mention
        # still gates replies too.
        reply_no_mention = {
            "channel": "C1",
            "user": "U_HUMAN",
            "text": "just a reply",
            "ts": "3.0",
            "thread_ts": "1.0",
        }
        await source._process_event(reply_no_mention, event_type_hint="message")
        assert source._queue.empty()

    async def test_passes_filter_require_mention_in_thread_only_lets_top_level_pass(self) -> None:
        """require_mention_in_thread_only=True (require_mention left False)
        lets any top-level (non-reply) message through unconditionally, while
        still gating thread replies on an explicit @bot mention. This is the
        opt-in, narrower alternative to require_mention that doesn't change
        require_mention's own semantics for existing configs."""
        source = self._make_source(require_mention_in_thread_only=True, bot_user_id="U_BOT")

        # Top-level message, no mention, no thread_ts -> not a reply -> passes.
        event_no_mention = {"channel": "C1", "user": "U_HUMAN", "text": "just talking", "ts": "1.0"}
        await source._process_event(event_no_mention, event_type_hint="message")
        assert not source._queue.empty()
        queued_event = source._queue.get_nowait()
        assert queued_event.text == "just talking"

        # Thread reply without mention -> dropped.
        reply_no_mention = {
            "channel": "C1",
            "user": "U_HUMAN",
            "text": "just a reply",
            "ts": "2.0",
            "thread_ts": "1.0",
        }
        await source._process_event(reply_no_mention, event_type_hint="message")
        assert source._queue.empty()

        # Thread reply with mention -> passes.
        reply_with_mention = {
            "channel": "C1",
            "user": "U_HUMAN",
            "text": "<@U_BOT> can you help",
            "ts": "3.0",
            "thread_ts": "1.0",
        }
        await source._process_event(reply_with_mention, event_type_hint="message")
        assert not source._queue.empty()
        queued_event = source._queue.get_nowait()
        assert queued_event.text == "<@U_BOT> can you help"

    async def test_passes_filter_allows_normal_messages(self) -> None:
        """Non-bot messages pass through when ignore_bots=True."""
        source = self._make_source(ignore_bots=True, bot_user_id="U_BOT")
        event = {"channel": "C1", "user": "U_HUMAN", "text": "hello world", "ts": "1234.5678"}

        await source._process_event(event, event_type_hint="message")
        assert not source._queue.empty()
        queued_event = source._queue.get_nowait()
        assert queued_event.scope_id == "C1"
        assert queued_event.text == "hello world"
        assert queued_event.user_id == "U_HUMAN"

    async def test_two_mentions_same_thread_share_thread_id_but_not_event_id(self) -> None:
        """Regression for the dedup key collapsing distinct in-thread mentions:
        thread_id must repeat (correct — same thread) but event_id must not
        (each message is a distinct occurrence). See WatchRunner._stream_source's
        dedup_key, which is built from thread_id AND event_id together."""
        source = self._make_source(require_mention=True, bot_user_id="U_BOT")
        await source._process_event(
            {"channel": "C1", "ts": "100.0", "text": "<@U_BOT> hi", "user": "U_HUMAN"},
            event_type_hint="message",
        )
        await source._process_event(
            {
                "channel": "C1",
                "thread_ts": "100.0",
                "ts": "101.5",
                "text": "<@U_BOT> again",
                "user": "U_HUMAN",
            },
            event_type_hint="message",
        )

        first = source._queue.get_nowait()
        second = source._queue.get_nowait()
        assert first.thread_id == second.thread_id == "100.0"
        assert first.event_id == "100.0"
        assert second.event_id == "101.5"

    async def test_redelivered_message_keeps_identical_event_id(self) -> None:
        """The same Slack event delivered twice (the case the cooldown exists
        for) must still collapse to the same identity."""
        source = self._make_source(bot_user_id="U_BOT")
        raw = {"channel": "C1", "ts": "100.0", "text": "hello", "user": "U_HUMAN"}
        await source._process_event(dict(raw), event_type_hint="message")
        await source._process_event(dict(raw), event_type_hint="message")

        first = source._queue.get_nowait()
        second = source._queue.get_nowait()
        assert first.event_id == second.event_id == "100.0"


# ---------------------------------------------------------------------------
# SlackBoltEventSource.start() — socket mode must not block forever
# ---------------------------------------------------------------------------


def _patch_slack_bolt(handler: Any) -> Any:
    """Build a sys.modules patch that fakes slack_bolt with the given handler."""
    handler_cls = MagicMock(return_value=handler)
    slack_bolt_app = MagicMock()
    slack_bolt_app.AsyncApp = MagicMock()
    socket_handler_mod = MagicMock()
    socket_handler_mod.AsyncSocketModeHandler = handler_cls
    modules = {
        "slack_bolt": MagicMock(),
        "slack_bolt.app": MagicMock(),
        "slack_bolt.app.async_app": slack_bolt_app,
        "slack_bolt.adapter": MagicMock(),
        "slack_bolt.adapter.socket_mode": MagicMock(),
        "slack_bolt.adapter.socket_mode.async_handler": socket_handler_mod,
    }
    return patch.dict("sys.modules", modules)


class TestSlackBoltEventSourceBoundedQueue:
    """The internal event queue is bounded — overflow drops (with a warning)
    instead of growing unbounded when the dispatch consumer stalls."""

    def _make_source(self, *, maxsize: int) -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(type="slack", config={"channel_ids": [], "events": ["message"]}, filter={})
        source = SlackBoltEventSource(trigger, credentials={})
        source._queue = asyncio.Queue(maxsize=maxsize)
        source._bot_user_id = "U_BOT"
        source._running = True
        return source

    async def test_overflow_drops_newest_and_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        source = self._make_source(maxsize=2)
        event = {"channel": "C1", "text": "hi", "ts": "1.0"}

        with caplog.at_level(logging.WARNING):
            await source._process_event(event, event_type_hint="message")
            await source._process_event(event, event_type_hint="message")
            # Third event overflows the maxsize=2 queue — must not raise.
            await source._process_event(dict(event, ts="2.0"), event_type_hint="message")

        assert source._queue.qsize() == 2
        assert "queue full" in caplog.text
        assert "message" in caplog.text

    async def test_queue_has_a_default_bound(self) -> None:
        from abt.watch.sources.slack import _DEFAULT_QUEUE_MAXSIZE, SlackBoltEventSource

        trigger = TriggerConfig(type="slack", config={"channel_ids": [], "events": ["message"]}, filter={})
        source = SlackBoltEventSource(trigger, credentials={})
        assert source._queue.maxsize == _DEFAULT_QUEUE_MAXSIZE > 0

    async def test_queue_maxsize_is_configurable(self) -> None:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(
            type="slack", config={"channel_ids": [], "events": ["message"], "queue_maxsize": 5}, filter={}
        )
        source = SlackBoltEventSource(trigger, credentials={})
        assert source._queue.maxsize == 5

    async def test_invalid_queue_maxsize_falls_back_to_default(self, caplog: pytest.LogCaptureFixture) -> None:
        from abt.watch.sources.slack import _DEFAULT_QUEUE_MAXSIZE, SlackBoltEventSource

        for bad in (0, -5, "not-a-number"):
            trigger = TriggerConfig(
                type="slack", config={"channel_ids": [], "events": ["message"], "queue_maxsize": bad}, filter={}
            )
            with caplog.at_level(logging.WARNING):
                source = SlackBoltEventSource(trigger, credentials={})
            assert source._queue.maxsize == _DEFAULT_QUEUE_MAXSIZE
            assert "queue_maxsize" in caplog.text


@pytest.fixture(autouse=True)
def _no_publish_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.watch.queue._PUBLISH_RETRY_DELAY_SECONDS", 0)


@pytest.fixture(autouse=True)
def _reset_slack_hubs() -> Any:
    """Clear the process-level hub registry between tests to avoid pollution."""
    from abt.watch.sources import _slack_hub

    _slack_hub._HUBS.clear()
    yield
    _slack_hub._HUBS.clear()


class TestSlackBoltEventSourceStart:
    """Regression: start() must use the non-blocking connect_async().

    start_async() ends in `await asyncio.sleep(inf)` and never returns, which
    wedged WatchRunner._start_source() so no stream task was ever created.
    The socket is now opened by the shared hub, not the source.
    """

    async def test_socket_mode_uses_connect_not_start(self) -> None:
        from abt.watch.sources import _slack_hub
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(
            type="slack",
            config={"channel_ids": ["C1"], "events": ["reaction_added"], "app_token": "xapp-1"},
        )
        source = SlackBoltEventSource(trigger, credentials={"bot_token": "xoxb-1"})

        handler = MagicMock()
        handler.connect_async = AsyncMock()
        handler.start_async = AsyncMock()

        with (
            _patch_slack_bolt(handler),
            patch.object(_slack_hub, "_resolve_bot_user_id", AsyncMock(return_value="U_BOT")),
        ):
            # Returns (does not block forever) — wait_for guards against regression.
            await asyncio.wait_for(source.start(), timeout=2.0)

        handler.connect_async.assert_awaited_once()
        handler.start_async.assert_not_called()
        assert source._running is True
        assert source._bot_user_id == "U_BOT"


@contextlib.contextmanager
def _fake_slack_web_sdk(client_factory: Any = None, *, sync_client_factory: Any = None):
    """Fake slack_sdk (both the async `slack_sdk.web.async_client.AsyncWebClient` used
    by _slack_progress and the sync top-level `slack_sdk.WebClient` used by
    SlackBoltEventSource._poll_fallback) via sys.modules, scoped to the `with` block.
    Mirrors _install_fake_slack_sdk in test_slack_extra.py — same reasoning: both call
    sites import slack_sdk lazily, inside a function, specifically so the rest of
    abt-core never needs the `slack` extra installed just to import the watch
    subsystem, so these tests must not require the real package to be importable
    either (CI's default test job does not install it — see .github/workflows/tests.yml).
    """
    async_client_module = types.ModuleType("slack_sdk.web.async_client")
    async_client_module.AsyncWebClient = client_factory or MagicMock()
    web_module = types.ModuleType("slack_sdk.web")
    web_module.async_client = async_client_module
    retry_module = types.ModuleType("slack_sdk.http_retry.builtin_async_handlers")
    retry_module.AsyncRateLimitErrorRetryHandler = MagicMock()
    http_retry_module = types.ModuleType("slack_sdk.http_retry")
    http_retry_module.builtin_async_handlers = retry_module
    sdk_module = types.ModuleType("slack_sdk")
    sdk_module.web = web_module
    sdk_module.http_retry = http_retry_module
    sdk_module.WebClient = sync_client_factory or MagicMock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "slack_sdk", sdk_module)
        mp.setitem(sys.modules, "slack_sdk.web", web_module)
        mp.setitem(sys.modules, "slack_sdk.web.async_client", async_client_module)
        mp.setitem(sys.modules, "slack_sdk.http_retry", http_retry_module)
        mp.setitem(sys.modules, "slack_sdk.http_retry.builtin_async_handlers", retry_module)
        yield


class TestSlackProgressModule:
    """Direct unit tests for abt.watch.sources._slack_progress, faking slack_sdk
    entirely (see _fake_slack_web_sdk) so no real Slack SDK network calls happen
    and the package need not be installed."""

    def _mock_client_cls(self, *, status_error: Exception | None = None, reaction_error: Exception | None = None):
        client = MagicMock()
        client.api_call = AsyncMock(side_effect=status_error)
        client.reactions_add = AsyncMock(side_effect=reaction_error)
        client.reactions_remove = AsyncMock()
        return MagicMock(return_value=client), client

    async def test_neither_enabled_returns_null_handle(self) -> None:
        from abt.watch.sources._slack_progress import NULL_PROGRESS_HANDLE, start_slack_progress

        handle = await start_slack_progress(bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts="1.0")
        assert handle is NULL_PROGRESS_HANDLE

    async def test_missing_channel_id_returns_null_handle_without_calling_slack(self) -> None:
        from abt.watch.sources._slack_progress import NULL_PROGRESS_HANDLE, start_slack_progress

        handle = await start_slack_progress(
            bot_token="xoxb-1",
            channel_id=None,
            thread_ts="1.0",
            message_ts="1.0",
            status_text="working",
            reaction="eyes",
        )
        assert handle is NULL_PROGRESS_HANDLE

    async def test_status_only_sets_and_clears(self) -> None:
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts=None, status_text="working"
            )
            await handle.finish()

        assert client.api_call.await_count == 2
        set_call, clear_call = client.api_call.await_args_list
        assert set_call.kwargs["json"] == {"channel_id": "C1", "thread_ts": "1.0", "status": "working"}
        assert clear_call.kwargs["json"] == {"channel_id": "C1", "thread_ts": "1.0", "status": ""}
        client.reactions_add.assert_not_awaited()

    async def test_reaction_only_adds_and_removes(self) -> None:
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts=None, message_ts="1.0", reaction="eyes"
            )
            await handle.finish()

        client.reactions_add.assert_awaited_once_with(channel="C1", timestamp="1.0", name="eyes")
        client.reactions_remove.assert_awaited_once_with(channel="C1", timestamp="1.0", name="eyes")
        client.api_call.assert_not_awaited()

    async def test_both_enabled_targets_thread_and_message_independently(self) -> None:
        """Status attaches to thread_ts (the thread), reaction to message_ts (the
        triggering message) — these differ for a thread reply."""
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="100.0",
                message_ts="101.5",
                status_text="working",
                reaction="eyes",
            )
            await handle.finish()

        set_call = client.api_call.await_args_list[0]
        assert set_call.kwargs["json"]["thread_ts"] == "100.0"
        client.reactions_add.assert_awaited_once_with(channel="C1", timestamp="101.5", name="eyes")

    async def test_status_call_failure_is_fail_open_and_skips_only_status(self) -> None:
        """One indicator failing must not prevent the other from starting."""
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls(status_error=RuntimeError("nope"))
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.0",
                status_text="working",
                reaction="eyes",
            )
            await handle.finish()

        client.reactions_add.assert_awaited_once()
        client.reactions_remove.assert_awaited_once()
        # setStatus called once (the failed initial attempt) — never a clear, since
        # no finisher is registered for an indicator that never successfully started.
        assert client.api_call.await_count == 1

    async def test_reaction_call_failure_never_calls_remove(self) -> None:
        """Regression guard for the missing_scope case observed in real validation:
        a failed add must not be followed by a remove attempt."""
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls(reaction_error=RuntimeError("missing_scope"))
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts=None, message_ts="1.0", reaction="eyes"
            )
            await handle.finish()

        client.reactions_add.assert_awaited_once()
        client.reactions_remove.assert_not_awaited()

    async def test_both_fail_finish_is_a_complete_no_op(self) -> None:
        """Unlike a synchronous implementation, a fire-and-forget start can't know
        synchronously whether it will fail — so the handle is never NULL_PROGRESS_HANDLE
        here. What must still hold: finish() makes no clearing calls for either
        indicator, since both start tasks resolve to failure."""
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls(status_error=RuntimeError("boom"), reaction_error=RuntimeError("boom"))
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.0",
                status_text="working",
                reaction="eyes",
            )
            await handle.finish()

        # Exactly the two failed initial attempts — no clear/remove for either.
        assert client.api_call.await_count == 1
        client.reactions_add.assert_awaited_once()
        client.reactions_remove.assert_not_awaited()

    async def test_finish_is_fail_open_when_clear_call_raises(self) -> None:
        from abt.watch.sources import _slack_progress

        cls, client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts=None, status_text="working"
            )
            # Let the fire-and-forget "set" task actually run (and succeed) before
            # making every later api_call raise — otherwise the mutation below could
            # race ahead of the scheduled task and break the set call instead of only
            # the clear call it's meant to target.
            await asyncio.sleep(0)
        client.api_call.side_effect = RuntimeError("network blip")
        # Must not raise even though the clear call fails.
        await handle.finish()
        assert client.api_call.await_count == 2  # the successful set, and the failed clear attempt

    async def test_start_slack_progress_does_not_block_on_the_slack_call(self) -> None:
        """Regression: start_slack_progress must return before its Slack call
        completes, not after — a live trigger's event loop awaits this directly
        (see WatchRunner._stream_source), so blocking here delays every later
        event in the stream on a real network round trip."""
        from abt.watch.sources import _slack_progress

        never_resolves: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        async def _hanging_call(*_args: Any, **_kwargs: Any) -> dict:
            await never_resolves
            return {"ok": True}

        client = MagicMock()
        client.api_call = _hanging_call
        cls = MagicMock(return_value=client)

        with _fake_slack_web_sdk(cls):
            # If start_slack_progress awaited the still-pending call, this would hang
            # and the test would fail on the wait_for timeout instead of completing.
            handle = await asyncio.wait_for(
                _slack_progress.start_slack_progress(
                    bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts=None, status_text="working"
                ),
                timeout=1.0,
            )
        never_resolves.set_result(None)
        await handle.finish()  # let the background task settle so it isn't torn down pending
        assert handle is not None


class TestClearSlackProgress:
    """clear_slack_progress: the data-driven clear a `watch consume` process runs for an
    indicator that `watch produce` set in another process."""

    def _mock_client_cls(self, *, status_error: Exception | None = None):
        client = MagicMock()
        client.api_call = AsyncMock(side_effect=status_error)
        client.reactions_remove = AsyncMock()
        return MagicMock(return_value=client), client

    @pytest.mark.parametrize(
        ("others", "text", "expected"),
        [(0, "working", [""]), (2, "working", ["working"]), (2, None, [])],
    )
    async def test_consumer_clear_respects_other_requests_in_the_thread(
        self, others: int, text: str | None, expected: list[str]
    ) -> None:
        """Another request still holds the thread: restore its status (or, from a producer that did not send
        the text, leave it alone) instead of clearing it."""
        from abt.watch.sources._slack_progress import clear_slack_progress

        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        refs = MagicMock(release_status=AsyncMock(return_value=others))
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await clear_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="1.0",
                message_ts=None,
                status=True,
                reaction=None,
                status_text=text,
                status_refs=refs,
            )

        assert refs.release_status.await_args_list[0] == call("C1:1.0", ":1.0")
        # Nobody else held it: one more look after clearing, for a message that registered meanwhile.
        assert refs.release_status.await_count == (2 if others == 0 and text else 1)
        assert statuses == expected

    async def test_consumer_reaction_is_removed_even_while_the_thread_is_held(self) -> None:
        """The reaction belongs to one message; another request in the thread is no reason to keep it."""
        from abt.watch.sources._slack_progress import clear_slack_progress

        cls, client = self._mock_client_cls()
        refs = MagicMock(release_status=AsyncMock(return_value=3))
        with _fake_slack_web_sdk(cls):
            await clear_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.5",
                status=True,
                reaction="eyes",
                status_text="working",
                status_refs=refs,
            )

        client.reactions_remove.assert_awaited_once_with(channel="C1", timestamp="1.5", name="eyes")

    async def test_status_only_clears_the_thread_status(self) -> None:
        from abt.watch.sources._slack_progress import clear_slack_progress

        cls, client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            await clear_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="100.0", message_ts="101.5", status=True, reaction=None
            )

        client.api_call.assert_awaited_once_with(
            "assistant.threads.setStatus", json={"channel_id": "C1", "thread_ts": "100.0", "status": ""}
        )
        client.reactions_remove.assert_not_awaited()

    async def test_reaction_only_removes_it_from_the_triggering_message(self) -> None:
        from abt.watch.sources._slack_progress import clear_slack_progress

        cls, client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            await clear_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="100.0",
                message_ts="101.5",
                status=False,
                reaction="eyes",
            )

        client.reactions_remove.assert_awaited_once_with(channel="C1", timestamp="101.5", name="eyes")
        client.api_call.assert_not_awaited()

    async def test_a_failed_status_clear_does_not_skip_the_reaction(self) -> None:
        from abt.watch.sources._slack_progress import clear_slack_progress

        cls, client = self._mock_client_cls(status_error=RuntimeError("network blip"))
        with _fake_slack_web_sdk(cls):
            await clear_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="100.0", message_ts="101.5", status=True, reaction="eyes"
            )

        client.reactions_remove.assert_awaited_once()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"channel_id": None, "thread_ts": "1.0", "message_ts": "1.0", "status": True, "reaction": "eyes"},
            {"channel_id": "C1", "thread_ts": None, "message_ts": None, "status": True, "reaction": "eyes"},
            {"channel_id": "C1", "thread_ts": "1.0", "message_ts": "1.0", "status": False, "reaction": None},
        ],
    )
    async def test_nothing_to_clear_never_builds_a_client(self, kwargs: dict[str, Any]) -> None:
        from abt.watch.sources._slack_progress import clear_slack_progress

        cls, _client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            await clear_slack_progress(bot_token="xoxb-1", **kwargs)

        cls.assert_not_called()

    async def test_settled_reports_only_the_indicators_that_landed(self) -> None:
        """A failed add (e.g. `already_reacted`) must not be reported, so a consumer never removes a
        reaction this request did not add — same rule as the local handle's skip-on-failed-set."""
        from abt.watch.sources import _slack_progress

        landed = asyncio.Event()

        async def _slow_set(*_args: Any, **_kwargs: Any) -> dict:
            await asyncio.sleep(0.02)
            landed.set()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _slow_set
        client.reactions_add = AsyncMock(side_effect=RuntimeError("already_reacted"))
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.0",
                status_text="working",
                reaction="eyes",
            )

        assert not landed.is_set()
        assert await handle.settled() == {"status"}  # waited for the slow set; no raise for the failed add
        assert landed.is_set()

    async def test_a_set_still_pending_after_the_bound_clears_itself_once_it_lands(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: after the bound the request is published anyway, so a worker may finish before the
        set lands. The handle must then report nothing (the request ships no indicator) and clear the late
        set itself — never leave it for a consumer clear that would arrive first."""
        from abt.watch.sources import _slack_progress

        monkeypatch.setattr(_slack_progress, "_SETTLE_TIMEOUT_SECONDS", 0.01)
        release = asyncio.Event()
        calls: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            calls.append(json["status"])
            if json["status"]:
                await release.wait()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts=None, status_text="working"
            )

        assert await asyncio.wait_for(handle.settled(), timeout=1.0) == frozenset()
        assert calls == ["working"]  # not cancelled by the bound, and not cleared before it landed
        release.set()
        await asyncio.wait_for(asyncio.gather(*_slack_progress._PENDING), timeout=1.0)
        assert calls == ["working", ""]

    async def test_finish_clears_only_once(self) -> None:
        """Regression: a late set schedules its own clear, and a failed publish then calls finish() too.
        Two clears would burn rate limit and could remove a reaction another workflow re-added."""
        from abt.watch.sources import _slack_progress

        calls: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            calls.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts=None, status_text="working"
            )
        await asyncio.gather(handle.finish(), handle.finish())
        await handle.finish()

        assert calls == ["working", ""]

    async def test_consumer_clear_retries_when_slack_rate_limits(self) -> None:
        """A burst of finished requests hits Slack's per-method limit; the clear must honour Retry-After
        rather than leave the indicator stuck."""
        from abt.watch.sources._slack_progress import clear_slack_progress

        cls, _client = self._mock_client_cls()
        with _fake_slack_web_sdk(cls):
            await clear_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts=None, status=True, reaction=None
            )

        assert len(cls.call_args.kwargs["retry_handlers"]) == 1

    async def test_no_indicator_is_started_while_too_many_calls_are_in_flight(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """During a Slack outage every call hangs until the client times out; past the cap the cosmetic
        indicator is skipped instead of retaining one more task per event."""
        from abt.watch.sources import _slack_progress

        monkeypatch.setattr(
            _slack_progress, "_PENDING", {MagicMock() for _ in range(_slack_progress._MAX_PENDING_CALLS)}
        )
        cls = MagicMock()
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="xoxb-1", channel_id="C1", thread_ts="1.0", message_ts="1.0", status_text="working"
            )

        assert handle is _slack_progress.NULL_PROGRESS_HANDLE
        cls.assert_not_called()

    async def test_the_last_request_in_a_thread_clears_the_status_and_the_others_restore_it(self) -> None:
        """Regression: the thread status is shared. Slack also drops it when the bot replies, so a request that
        finishes while another is still running must put it back; only the last one clears."""
        from abt.watch.sources._slack_progress import InProcessStatusRefs, start_slack_progress

        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        refs = InProcessStatusRefs()
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            first = await start_slack_progress(
                bot_token="t",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.0",
                status_text="working",
                status_refs=refs,
            )
            second = await start_slack_progress(
                bot_token="t",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.1",
                status_text="working",
                status_refs=refs,
            )
            await first.settled()
            await second.settled()
            statuses.clear()

            await first.finish()
            assert statuses == ["working"]  # second is still running: restored, not cleared
            await second.finish()

        assert statuses == ["working", ""]

    async def test_a_different_thread_is_not_held_by_this_one(self) -> None:
        from abt.watch.sources._slack_progress import InProcessStatusRefs, start_slack_progress

        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        refs = InProcessStatusRefs()
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            first = await start_slack_progress(
                bot_token="t",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.0",
                status_text="working",
                status_refs=refs,
            )
            other = await start_slack_progress(
                bot_token="t",
                channel_id="C1",
                thread_ts="2.0",
                message_ts="2.0",
                status_text="working",
                status_refs=refs,
            )
            await first.settled()
            await other.settled()
            statuses.clear()
            await first.finish()

        assert statuses == [""]

    async def test_a_set_that_failed_gives_its_hold_back(self) -> None:
        """No lingering hold without a landed set: the request ships no `status`, so nothing would ever
        release it, and every later run in that thread would restore the status instead of clearing it."""
        from abt.watch.sources._slack_progress import start_slack_progress

        refs = MagicMock(hold_status=AsyncMock(), release_status=AsyncMock(return_value=0))
        client = MagicMock()
        client.api_call = AsyncMock(side_effect=RuntimeError("not_allowed_token_type"))
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await start_slack_progress(
                bot_token="t", channel_id="C1", thread_ts="1.0", message_ts="1.0", status_text="w", status_refs=refs
            )
            assert await handle.settled() == frozenset()
            await handle.finish()

        refs.hold_status.assert_awaited_once_with("C1:1.0", ":1.0")
        refs.release_status.assert_awaited_once_with("C1:1.0", ":1.0")  # the give-back; finish() skips the clear

    async def test_the_hold_exists_by_the_time_settled_returns(self) -> None:
        """The producer publishes right after settled(); a worker that finishes first must find the hold."""
        from abt.watch.sources._slack_progress import start_slack_progress

        order: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            await asyncio.sleep(0.02)
            order.append("set")
            return {"ok": True}

        async def _hold(key: str, member: str) -> None:
            order.append(f"hold {key} {member}")

        client = MagicMock()
        client.api_call = _api_call
        refs = MagicMock(hold_status=_hold)
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await start_slack_progress(
                bot_token="t", channel_id="C1", thread_ts="1.0", message_ts="1.0", status_text="w", status_refs=refs
            )
            await handle.settled()

        assert order == ["hold C1:1.0 :1.0", "set"]

    async def test_a_status_that_cannot_be_registered_is_not_set_at_all(self) -> None:
        """Regression: an unregistered status could be cleared by, or clear, another message's. Registering
        first means a failure leaves nothing to take back, and the set is reported as failed so no consumer
        ever releases a hold that does not exist."""
        from abt.watch.sources._slack_progress import start_slack_progress

        client = MagicMock()
        client.api_call = AsyncMock(return_value={"ok": True})
        refs = MagicMock(
            hold_status=AsyncMock(side_effect=RuntimeError("redis down")), release_status=AsyncMock(return_value=0)
        )
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await start_slack_progress(
                bot_token="t", channel_id="C1", thread_ts="1.0", message_ts="1.0", status_text="w", status_refs=refs
            )
            assert await handle.settled() == frozenset()
            await handle.finish()

        client.api_call.assert_not_awaited()
        refs.release_status.assert_not_awaited()

    async def test_a_broken_release_falls_back_to_clearing(self) -> None:
        """Redis is plumbing for a cosmetic status: when the release fails the status is cleared as it was
        before the hold existed, never left behind."""
        from abt.watch.sources._slack_progress import start_slack_progress

        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            return {"ok": True}

        refs = MagicMock(hold_status=AsyncMock(), release_status=AsyncMock(side_effect=RuntimeError("redis down")))
        client = MagicMock()
        client.api_call = _api_call
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await start_slack_progress(
                bot_token="t", channel_id="C1", thread_ts="1.0", message_ts="1.0", status_text="w", status_refs=refs
            )
            await handle.settled()
            await handle.finish()

        assert statuses == ["w", ""]

    async def test_releasing_twice_does_not_consume_another_messages_hold(self) -> None:
        """Regression: under `--acks-late` a failed run is redelivered and its completion hook runs again. The
        second release must not take away the hold of a different message in the thread."""
        from abt.watch.sources._slack_progress import InProcessStatusRefs

        refs = InProcessStatusRefs()
        await refs.hold_status("C1:1.0", "1.0")
        await refs.hold_status("C1:1.0", "1.1")

        assert await refs.release_status("C1:1.0", "1.0") == 1
        assert await refs.release_status("C1:1.0", "1.0") == 1  # redelivered: still holds 1.1
        assert await refs.release_status("C1:1.0", "9.9") == 1  # never held: still holds 1.1
        assert await refs.release_status("C1:1.0", "1.1") == 0

    async def test_a_message_that_starts_while_a_clear_is_in_flight_gets_its_status_back(self) -> None:
        """Regression: A's release finds nobody left, then B sets and registers its status while A's clear is
        still on the wire, and A's clear lands after B's set. B is registered by then, so A must look again
        after clearing and restore it."""
        from abt.watch.sources._slack_progress import InProcessStatusRefs, start_slack_progress

        statuses: list[str] = []
        clear_started = asyncio.Event()
        let_clear_land = asyncio.Event()

        async def _api_call(_method: str, *, json: dict) -> dict:
            if json["status"] == "" and not clear_started.is_set():
                clear_started.set()
                await let_clear_land.wait()  # A's clear is slow
            statuses.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        refs = InProcessStatusRefs()

        async def _start(ts: str) -> Any:
            handle = await start_slack_progress(
                bot_token="t",
                channel_id="C1",
                thread_ts="1.0",
                message_ts=ts,
                status_text="working",
                status_refs=refs,
            )
            await handle.settled()
            return handle

        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            first = await _start("1.0")
            statuses.clear()
            finishing = asyncio.create_task(first.finish())
            await clear_started.wait()  # A has released (nobody left) and its clear is in flight
            await _start("1.1")  # B sets and registers meanwhile
            let_clear_land.set()
            await finishing

        assert statuses == ["working", "", "working"]

    async def test_a_late_set_releases_its_hold_when_the_producer_cleans_it_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from abt.watch.sources import _slack_progress
        from abt.watch.sources._slack_progress import InProcessStatusRefs, start_slack_progress

        monkeypatch.setattr(_slack_progress, "_SETTLE_TIMEOUT_SECONDS", 0.01)
        release = asyncio.Event()

        async def _api_call(_method: str, *, json: dict) -> dict:
            if json["status"]:
                await release.wait()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        refs = InProcessStatusRefs()
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            handle = await start_slack_progress(
                bot_token="t", channel_id="C1", thread_ts="1.0", message_ts="1.0", status_text="w", status_refs=refs
            )
            assert await handle.settled() == frozenset()
            release.set()
            await asyncio.wait_for(asyncio.gather(*_slack_progress._PENDING), timeout=1.0)

        assert refs._members == {}

    async def test_the_cap_leaves_room_for_both_calls_of_one_indicator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A status plus a reaction is two calls, so one slot short of the cap is already too full."""
        from abt.watch.sources import _slack_progress

        limit = _slack_progress._MAX_PENDING_CALLS
        monkeypatch.setattr(_slack_progress, "_PENDING", {MagicMock() for _ in range(limit - 1)})
        cls = MagicMock()
        with _fake_slack_web_sdk(cls):
            handle = await _slack_progress.start_slack_progress(
                bot_token="t",
                channel_id="C1",
                thread_ts="1.0",
                message_ts="1.0",
                status_text="working",
                reaction="eyes",
            )

        assert handle is _slack_progress.NULL_PROGRESS_HANDLE
        cls.assert_not_called()

    async def test_null_handle_settles_immediately(self) -> None:
        from abt.watch.sources._slack_progress import NULL_PROGRESS_HANDLE

        assert await NULL_PROGRESS_HANDLE.settled() == frozenset()

    async def test_start_task_is_held_until_it_finishes(self) -> None:
        """Regression: under `watch produce` nothing keeps the fire-and-forget "set" call alive
        once the request is published, and the event loop only holds tasks weakly."""
        from abt.watch.sources import _slack_progress

        release = asyncio.Event()

        async def _slow_call() -> None:
            await release.wait()

        task = _slack_progress._fire_and_forget(_slow_call(), label="slow")
        assert task in _slack_progress._PENDING

        release.set()
        await task
        await asyncio.sleep(0)
        assert task not in _slack_progress._PENDING


class TestSlackBoltEventSourceStartProgress:
    """SlackBoltEventSource.start_progress: config parsing + delegation to
    start_slack_progress, without hitting real Slack."""

    def _make_source(self, *, config: dict[str, Any] | None = None, bot_token: str | None = "xoxb-1") -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(type="slack", config=config or {})
        source = SlackBoltEventSource(trigger, credentials={})
        source._bot_token = bot_token
        return source

    async def test_disabled_by_default_returns_null_handle(self) -> None:
        from abt.watch.sources._slack_progress import NULL_PROGRESS_HANDLE

        source = self._make_source(config={})
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")
        assert await source.start_progress(event) is NULL_PROGRESS_HANDLE

    async def test_no_bot_token_returns_null_handle_even_if_enabled(self) -> None:
        """Defensive: start_progress must never be the reason a dispatch crashes
        just because start() failed to populate a token."""
        from abt.watch.sources._slack_progress import NULL_PROGRESS_HANDLE

        source = self._make_source(config={"progress": True}, bot_token=None)
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")
        assert await source.start_progress(event) is NULL_PROGRESS_HANDLE

    async def test_progress_enabled_calls_start_slack_progress_with_default_text(self) -> None:
        source = self._make_source(config={"progress": True})
        event = TriggerEvent(
            source_type="slack", event_type="message", scope_id="C1", thread_id="100.0", event_id="101.5"
        )

        with patch("abt.watch.sources.slack.start_slack_progress", AsyncMock()) as mock_start:
            await source.start_progress(event)

        mock_start.assert_awaited_once_with(
            bot_token="xoxb-1",
            channel_id="C1",
            thread_ts="100.0",
            message_ts="101.5",
            status_text="is working on it…",
            reaction=None,
            status_refs=None,
            owner="",
        )

    async def test_custom_progress_text_is_forwarded(self) -> None:
        source = self._make_source(config={"progress": True, "progress_text": "is investigating…"})
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        with patch("abt.watch.sources.slack.start_slack_progress", AsyncMock()) as mock_start:
            await source.start_progress(event)

        assert mock_start.call_args.kwargs["status_text"] == "is investigating…"

    async def test_progress_reaction_only_leaves_status_text_none(self) -> None:
        """progress_reaction alone (no progress: true) must not also turn on native status."""
        source = self._make_source(config={"progress_reaction": "eyes"})
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        with patch("abt.watch.sources.slack.start_slack_progress", AsyncMock()) as mock_start:
            await source.start_progress(event)

        mock_start.assert_awaited_once()
        assert mock_start.call_args.kwargs["status_text"] is None
        assert mock_start.call_args.kwargs["reaction"] == "eyes"

    async def test_both_progress_and_reaction_forwarded_together(self) -> None:
        source = self._make_source(config={"progress": True, "progress_reaction": "wat-frog"})
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        with patch("abt.watch.sources.slack.start_slack_progress", AsyncMock()) as mock_start:
            await source.start_progress(event)

        assert mock_start.call_args.kwargs["status_text"] == "is working on it…"
        assert mock_start.call_args.kwargs["reaction"] == "wat-frog"


class TestSlackBoltEventSourceProgressWire:
    """progress_wire: the plain-data description of the indicators that landed, which rides the queue."""

    def _make_source(self, *, config: dict[str, Any] | None = None, credentials: str | None = "slack") -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        return SlackBoltEventSource(TriggerConfig(type="slack", credentials=credentials, config=config or {}))

    _BOTH = {"progress": True, "progress_reaction": "eyes"}

    def test_nothing_landed_means_nothing_to_clear(self) -> None:
        assert self._make_source(config=self._BOTH).progress_wire(frozenset()) is None

    def test_status_only(self) -> None:
        wire = self._make_source(config=self._BOTH).progress_wire(frozenset({"status"}))
        assert wire == {"credentials": "slack", "status": True, "status_text": "is working on it…", "reaction": None}

    def test_reaction_only(self) -> None:
        wire = self._make_source(config=self._BOTH).progress_wire(frozenset({"reaction"}))
        assert wire == {"credentials": "slack", "status": False, "status_text": None, "reaction": "eyes"}

    def test_both(self) -> None:
        wire = self._make_source(config=self._BOTH).progress_wire(frozenset({"status", "reaction"}))
        assert wire == {"credentials": "slack", "status": True, "status_text": "is working on it…", "reaction": "eyes"}

    def test_trigger_without_a_credentials_namespace(self) -> None:
        wire = self._make_source(config=self._BOTH, credentials=None).progress_wire(frozenset({"status"}))
        assert wire is not None and wire["credentials"] is None

    def test_wire_never_carries_the_token(self) -> None:
        source = self._make_source(config=self._BOTH)
        source._bot_token = "xoxb-secret"
        assert "xoxb-secret" not in repr(source.progress_wire(frozenset({"status", "reaction"})))


class TestClearProgressFromWire:
    """clear_progress_from_wire: the consumer side. Its inputs come off a queue, so none are trusted."""

    _EVENT = {"scope_id": "C1", "thread_id": "100.0", "event_id": "101.5"}

    async def test_profile_token_wins_over_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from abt.watch.sources.slack import clear_progress_from_wire

        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
        with patch("abt.watch.sources.slack.clear_slack_progress", AsyncMock()) as mock_clear:
            await clear_progress_from_wire(
                {"status": True, "reaction": "eyes"}, self._EVENT, credentials={"bot_token": "xoxb-profile"}
            )

        mock_clear.assert_awaited_once_with(
            bot_token="xoxb-profile",
            channel_id="C1",
            thread_ts="100.0",
            message_ts="101.5",
            status=True,
            reaction="eyes",
            status_text=None,
            status_refs=None,
            owner="",
        )

    async def test_falls_back_to_env_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from abt.watch.sources.slack import clear_progress_from_wire

        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
        with patch("abt.watch.sources.slack.clear_slack_progress", AsyncMock()) as mock_clear:
            await clear_progress_from_wire({"status": True}, self._EVENT, credentials={})

        assert mock_clear.call_args.kwargs["bot_token"] == "xoxb-env"

    async def test_no_token_anywhere_clears_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from abt.watch.sources.slack import clear_progress_from_wire

        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        with patch("abt.watch.sources.slack.clear_slack_progress", AsyncMock()) as mock_clear:
            await clear_progress_from_wire({"status": True, "reaction": "eyes"}, self._EVENT, credentials={})

        mock_clear.assert_not_awaited()

    async def test_no_token_warns_once_per_process_then_stays_quiet(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A consumer that has no Slack token has none for every message; one warning surfaces the setup
        problem, a warning per request would be noise for a consumer that lacks it on purpose."""
        from abt.watch.sources import slack
        from abt.watch.sources.slack import clear_progress_from_wire

        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        monkeypatch.setattr(slack, "_warned_no_clear_token", [])
        with caplog.at_level("DEBUG", logger="abt.watch.sources.slack"):
            for _ in range(3):
                await clear_progress_from_wire({"status": True}, self._EVENT, credentials={})

        levels = [r.levelname for r in caplog.records if "no bot token" in r.getMessage()]
        assert levels == ["WARNING", "DEBUG", "DEBUG"]

    async def test_malformed_wire_fields_are_ignored_not_raised_on(self) -> None:
        from abt.watch.sources.slack import clear_progress_from_wire

        with patch("abt.watch.sources.slack.clear_slack_progress", AsyncMock()) as mock_clear:
            await clear_progress_from_wire(
                {"status": "yes", "reaction": 123, "status_text": ["x"]},
                {"scope_id": 5, "thread_id": None, "event_id": ["x"]},
                credentials={"bot_token": "xoxb-1"},
            )

        mock_clear.assert_awaited_once_with(
            bot_token="xoxb-1",
            channel_id=None,
            thread_ts=None,
            message_ts=None,
            status=False,
            reaction=None,
            status_text=None,
            status_refs=None,
            owner="",
        )


class TestOverlappingMessagesShareOneThreadStatus:
    """Producer and consumer around a real (fake) Redis count: two messages in one thread, two consumers."""

    async def test_only_the_last_consumer_to_finish_clears_the_thread_status(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch.queue import RedisQueue
        from abt.watch.sources._slack_progress import start_slack_progress
        from abt.watch.sources.slack import SlackBoltEventSource, clear_progress_from_wire

        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            queue = RedisQueue("redis://localhost:6379", consumer_name="w")
        source = SlackBoltEventSource(
            TriggerConfig(type="slack", credentials=None, config={"progress": True}), credentials={}
        )

        async def _produce(ts: str) -> dict[str, Any]:
            """What `watch produce` does for one message: set, wait for it, describe it."""
            handle = await start_slack_progress(
                bot_token="xoxb-1",
                channel_id="C1",
                thread_ts="1.0",
                message_ts=ts,
                status_text=source._progress_text,
                status_refs=queue,
            )
            return source.progress_wire(await handle.settled())

        async def _consume(ts: str, progress: dict[str, Any]) -> None:
            event = {"scope_id": "C1", "thread_id": "1.0", "event_id": ts}
            await clear_progress_from_wire(progress, event, credentials={"bot_token": "xoxb-1"}, status_refs=queue)

        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            first = await _produce("1.0")
            second = await _produce("1.1")
            statuses.clear()

            await _consume("1.0", first)
            assert statuses == [source._progress_text]  # the second message is still running
            await _consume("1.1", second)

        assert statuses == [source._progress_text, ""]
        assert await queue._client.keys("abt:progress:status:*") == []
        await queue.close()

    async def test_two_workflows_on_one_message_do_not_share_a_hold(self) -> None:
        """Regression: the runner lets several workflows handle the same Slack message. Keyed by the message
        alone they would share one member, and the first to finish would clear the other's status."""
        import fakeredis.aioredis as fakeredis_aioredis

        from abt.watch.queue import RedisQueue
        from abt.watch.sources._slack_progress import start_slack_progress
        from abt.watch.sources.slack import clear_progress_from_wire

        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            queue = RedisQueue("redis://localhost:6379", consumer_name="w")
        event = {"scope_id": "C1", "thread_id": "1.0", "event_id": "1.0"}
        progress = {"credentials": None, "status": True, "status_text": "working", "reaction": None}

        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            for workflow in ("triage", "summarise"):
                handle = await start_slack_progress(
                    bot_token="xoxb-1",
                    channel_id="C1",
                    thread_ts="1.0",
                    message_ts="1.0",
                    status_text="working",
                    status_refs=queue,
                    owner=workflow,
                )
                await handle.settled()
            statuses.clear()

            creds = {"bot_token": "xoxb-1"}
            await clear_progress_from_wire(progress, event, credentials=creds, status_refs=queue, owner="triage")
            assert statuses == ["working"]  # summarise is still running on the same message
            await clear_progress_from_wire(progress, event, credentials=creds, status_refs=queue, owner="summarise")

        assert statuses == ["working", ""]
        await queue.close()


class TestSlackHub:
    """The shared hub opens one socket per token pair and fans out to all sources."""

    async def test_two_sources_share_one_socket_and_both_receive(self) -> None:
        """Core regression: a single event reaches every subscribed source."""
        from abt.watch.sources import _slack_hub
        from abt.watch.sources.slack import SlackBoltEventSource

        def _make(channel: str) -> SlackBoltEventSource:
            trigger = TriggerConfig(
                type="slack",
                config={"channel_ids": [channel], "events": ["message"], "app_token": "xapp-1"},
            )
            return SlackBoltEventSource(trigger, credentials={"bot_token": "xoxb-1"})

        src_a = _make("C1")
        src_b = _make("C1")

        handler = MagicMock()
        handler.connect_async = AsyncMock()
        handler.close_async = AsyncMock()

        with (
            _patch_slack_bolt(handler),
            patch.object(_slack_hub, "_resolve_bot_user_id", AsyncMock(return_value="U_BOT")),
        ):
            await src_a.start()
            await src_b.start()

            # Both sources resolved the same hub; the socket opened exactly once.
            assert src_a._hub is src_b._hub
            handler.connect_async.assert_awaited_once()

            # One event fanned out to the hub reaches BOTH sources' queues.
            event = {"channel": "C1", "user": "U_HUMAN", "text": "hello", "ts": "1.0"}
            await src_a._hub._fanout(event, "message")

            assert not src_a._queue.empty()
            assert not src_b._queue.empty()
            assert src_a._queue.get_nowait().text == "hello"
            assert src_b._queue.get_nowait().text == "hello"

    async def test_socket_closes_only_after_last_detach(self) -> None:
        from abt.watch.sources import _slack_hub
        from abt.watch.sources.slack import SlackBoltEventSource

        def _make() -> SlackBoltEventSource:
            trigger = TriggerConfig(
                type="slack",
                config={"channel_ids": ["C1"], "events": ["message"], "app_token": "xapp-1"},
            )
            return SlackBoltEventSource(trigger, credentials={"bot_token": "xoxb-1"})

        src_a = _make()
        src_b = _make()

        handler = MagicMock()
        handler.connect_async = AsyncMock()
        handler.close_async = AsyncMock()

        with (
            _patch_slack_bolt(handler),
            patch.object(_slack_hub, "_resolve_bot_user_id", AsyncMock(return_value="U_BOT")),
        ):
            await src_a.start()
            await src_b.start()

            await src_a.stop()
            handler.close_async.assert_not_called()  # src_b still attached

            await src_b.stop()
            handler.close_async.assert_awaited_once()  # last subscriber gone

    async def test_distinct_token_pairs_get_distinct_hubs(self) -> None:
        from abt.watch.sources._slack_hub import get_or_create_hub

        hub1 = await get_or_create_hub("xoxb-1", "xapp-1")
        hub1_again = await get_or_create_hub("xoxb-1", "xapp-1")
        hub2 = await get_or_create_hub("xoxb-2", "xapp-2")

        assert hub1 is hub1_again
        assert hub1 is not hub2

    async def test_one_failing_subscriber_does_not_block_others(self) -> None:
        from abt.watch.sources._slack_hub import _SlackHub

        hub = _SlackHub("xoxb-1", "xapp-1")
        received: list[str] = []

        async def bad(_event: dict, _hint: str) -> None:
            raise RuntimeError("boom")

        async def good(event: dict, _hint: str) -> None:
            received.append(event["text"])

        hub._subscribers.add(bad)
        hub._subscribers.add(good)

        await hub._fanout({"text": "hi"}, "message")
        assert received == ["hi"]

    async def test_on_hub_event_routes_reaction_vs_message(self) -> None:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(
            type="slack",
            config={"channel_ids": [], "events": ["message", "reaction_added"]},
        )
        source = SlackBoltEventSource(trigger, credentials={})
        source._bot_user_id = "U_BOT"
        source._running = True

        with (
            patch.object(source, "_process_event", new_callable=AsyncMock) as proc,
            patch.object(source, "_spawn_reaction") as react,
        ):
            await source._on_hub_event({"text": "hi"}, "message")
            await source._on_hub_event({"reaction": "eyes"}, "reaction_added")

        proc.assert_awaited_once()
        assert proc.await_args.kwargs["event_type_hint"] == "message"
        react.assert_called_once_with({"reaction": "eyes"})

    async def test_on_hub_event_does_not_await_the_reaction_lookup(self) -> None:
        """The reaction path resolves a thread root over the Slack API, and
        ``_SlackHub._fanout`` awaits every subscriber — so ``_on_hub_event`` must
        hand it to a task and return, not block the shared socket on the round trip."""
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(type="slack", config={"channel_ids": [], "events": ["reaction_added"]})
        source = SlackBoltEventSource(trigger, credentials={})
        source._running = True

        released = asyncio.Event()
        entered = asyncio.Event()

        async def _slow_reaction(event: dict) -> None:
            entered.set()
            await released.wait()

        with patch.object(source, "_enqueue_reaction", new=_slow_reaction):
            await asyncio.wait_for(source._on_hub_event({"reaction": "eyes"}, "reaction_added"), timeout=1.0)
            assert len(source._reaction_tasks) == 1  # scheduled, not awaited
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            released.set()
            await asyncio.gather(*source._reaction_tasks)

        assert source._reaction_tasks == set()  # done-callback dropped the reference

    async def test_stop_cancels_in_flight_reaction_tasks(self) -> None:
        """A stopped source's queue is never drained again — don't leave the handler
        pending for the loop to complain about at shutdown."""
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(type="slack", config={"channel_ids": [], "events": ["reaction_added"]})
        source = SlackBoltEventSource(trigger, credentials={})
        source._running = True

        async def _slow_reaction(event: dict) -> None:
            await asyncio.sleep(3600)

        with patch.object(source, "_enqueue_reaction", new=_slow_reaction):
            await source._on_hub_event({"reaction": "eyes"}, "reaction_added")
            (task,) = source._reaction_tasks
            await source.stop()
            await asyncio.gather(task, return_exceptions=True)

        assert task.cancelled()
        assert source._reaction_tasks == set()

    async def test_spawned_reaction_failure_is_logged_not_raised(self) -> None:
        """A raising reaction handler must not surface as an unretrieved task exception."""
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(type="slack", config={"channel_ids": [], "events": ["reaction_added"]})
        source = SlackBoltEventSource(trigger, credentials={})
        source._running = True

        async def _boom(event: dict) -> None:
            raise RuntimeError("boom")

        with (
            patch.object(source, "_enqueue_reaction", new=_boom),
            patch("abt.watch.sources.slack.logger") as log,
        ):
            await source._on_hub_event({"reaction": "eyes"}, "reaction_added")
            await asyncio.gather(*source._reaction_tasks, return_exceptions=True)
            await asyncio.sleep(0)  # let the done-callback run

        assert log.warning.called
        assert source._reaction_tasks == set()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TestTriggerEvent:
    """Tests for TriggerEvent dataclass."""

    def test_trigger_event_frozen(self) -> None:
        """TriggerEvent is immutable (frozen dataclass)."""
        event = TriggerEvent(
            source_type="slack",
            event_type="message",
            scope_id="C1",
            thread_id="ts1",
            text="hello",
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            event.text = "modified"  # type: ignore[misc]

    def test_resolve_vars_substitution(self) -> None:
        """resolve_vars correctly substitutes event fields."""
        event = TriggerEvent(
            source_type="slack",
            event_type="message",
            scope_id="C123",
            thread_id="1234.5678",
            user_id="U_ABC",
            text="alert fired",
        )
        vars_template = {
            "channel": "{{ event.scope_id }}",
            "thread": "{{ event.thread_id }}",
            "combined": "user={{ event.user_id }} text={{ event.text }}",
        }
        resolved = event.resolve_vars(vars_template)
        assert resolved["channel"] == "C123"
        assert resolved["thread"] == "1234.5678"
        assert resolved["combined"] == "user=U_ABC text=alert fired"


class TestEventThreadKey:
    """event_thread_key — the checkpoint thread-id a triggered dispatch runs under."""

    def test_matches_the_slack_source_adapter_key(self) -> None:
        """A watcher-dispatched Slack run must land on the same checkpoint thread
        an equivalent `abt run` does, where the source derives the key itself."""
        from abt.adapters.slack import slack_thread_key

        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C123", thread_id="1699.0001")
        derived = slack_thread_key(credentials={}, config={"channel_id": "C123", "thread_ts": "1699.0001"})
        assert event_thread_key(dataclasses.asdict(event)) == derived == "slack:C123:1699.0001"

    def test_ignores_event_id_so_a_whole_thread_shares_one_key(self) -> None:
        """The dedup key needs per-occurrence identity; the thread key must not have
        it, or every reply would checkpoint into its own cold conversation."""
        first = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1", event_id="ts1")
        reply = TriggerEvent(
            source_type="slack", event_type="thread_reply", scope_id="C1", thread_id="ts1", event_id="ts2"
        )
        assert event_thread_key(dataclasses.asdict(first)) == event_thread_key(dataclasses.asdict(reply))

    def test_none_when_event_has_no_thread(self) -> None:
        """A cron tick has a scope but no conversation — nothing to resume."""
        event = TriggerEvent(source_type="cron", event_type="scheduled", scope_id="nightly")
        assert event_thread_key(dataclasses.asdict(event)) is None

    @pytest.mark.parametrize(
        "event",
        [
            {"source_type": "slack", "scope_id": "", "thread_id": "ts1"},
            {"source_type": "", "scope_id": "C1", "thread_id": "ts1"},
            {"source_type": "slack", "scope_id": "C1", "thread_id": "   "},
            {},
        ],
    )
    def test_none_on_incomplete_identity(self, event: dict[str, Any]) -> None:
        """A partial key would silently bucket unrelated threads together."""
        assert event_thread_key(event) is None


class TestTriggerConfig:
    """Tests for TriggerConfig dataclass."""

    def test_trigger_config_defaults(self) -> None:
        """TriggerConfig with no args has sensible defaults."""
        config = TriggerConfig()
        assert config.name == ""
        assert config.type == ""
        assert config.credentials is None
        assert config.config == {}
        assert config.filter == {}
        assert config.vars == {}

    def test_trigger_config_frozen(self) -> None:
        """TriggerConfig is immutable (frozen dataclass)."""
        config = TriggerConfig(name="test", type="slack")
        with pytest.raises(dataclasses.FrozenInstanceError):
            config.name = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# SlackBoltEventSource — reaction_added filter logic
# ---------------------------------------------------------------------------


class TestSlackReactionFilter:
    """Tests for the reaction_added filter path in SlackBoltEventSource."""

    def _make_source(
        self,
        *,
        channel_ids: list[str] | None = None,
        reactions: list[str] | None = None,
        ignore_bots: bool | dict[str, Any] = True,
        ignore_humans: bool | dict[str, Any] = False,
        ignore_users: list[str] | None = None,
        bot_user_id: str | None = "U_BOT",
        events: list[str] | None = None,
    ) -> Any:
        filter_cfg: dict[str, Any] = {
            "ignore_bots": ignore_bots,
            "ignore_humans": ignore_humans,
            "ignore_users": ignore_users or [],
        }
        if reactions is not None:
            filter_cfg["reactions"] = reactions
        trigger = TriggerConfig(
            type="slack",
            config={
                "channel_ids": channel_ids or [],
                "events": events if events is not None else ["reaction_added"],
            },
            filter=filter_cfg,
        )
        from abt.watch.sources.slack import SlackBoltEventSource

        source = SlackBoltEventSource(trigger, credentials={})
        source._bot_user_id = bot_user_id
        return source

    def _reaction_event(
        self,
        *,
        reaction: str = "eyes",
        channel: str = "C1",
        user: str = "U_HUMAN",
        ts: str = "1234.0",
    ) -> dict:
        return {
            "reaction": reaction,
            "item": {"channel": channel, "ts": ts},
            "user": user,
            "event_ts": ts,
        }

    # -- tests --

    async def test_allowed_reaction_passes(self) -> None:
        source = self._make_source(reactions=["eyes", "sos"])
        event = self._reaction_event(reaction="eyes")
        await source._enqueue_reaction(event)
        assert not source._queue.empty()
        ev = source._queue.get_nowait()
        assert ev.text == "eyes"

    async def test_disallowed_reaction_filtered(self) -> None:
        source = self._make_source(reactions=["eyes", "sos"])
        await source._enqueue_reaction(self._reaction_event(reaction="+1"))
        assert source._queue.empty()

    async def test_no_reactions_filter_passes_any(self) -> None:
        source = self._make_source(reactions=None)
        await source._enqueue_reaction(self._reaction_event(reaction="thumbsup"))
        assert not source._queue.empty()

    async def test_empty_reactions_list_passes_any(self) -> None:
        """Empty list = no restriction (same as omitted)."""
        source = self._make_source(reactions=[])
        await source._enqueue_reaction(self._reaction_event(reaction="thumbsdown"))
        assert not source._queue.empty()

    async def test_wrong_channel_filtered(self) -> None:
        source = self._make_source(channel_ids=["C1"], reactions=None)
        await source._enqueue_reaction(self._reaction_event(channel="C_OTHER"))
        assert source._queue.empty()

    async def test_correct_channel_passes(self) -> None:
        source = self._make_source(channel_ids=["C1"], reactions=None)
        await source._enqueue_reaction(self._reaction_event(channel="C1"))
        assert not source._queue.empty()

    async def test_bot_reaction_filtered(self) -> None:
        source = self._make_source(ignore_bots=True, bot_user_id="U_BOT")
        await source._enqueue_reaction(self._reaction_event(user="U_BOT"))
        assert source._queue.empty()

    async def test_bot_reaction_allowed_when_ignore_bots_false(self) -> None:
        source = self._make_source(ignore_bots=False, bot_user_id="U_BOT")
        await source._enqueue_reaction(self._reaction_event(user="U_BOT"))
        assert not source._queue.empty()

    async def test_reaction_from_ignored_user_filtered(self) -> None:
        source = self._make_source(ignore_bots=False, ignore_users=["U_MAINTAINER"])
        await source._enqueue_reaction(self._reaction_event(user="U_MAINTAINER"))
        assert source._queue.empty()

    async def test_reaction_from_non_ignored_user_passes(self) -> None:
        source = self._make_source(ignore_bots=False, ignore_users=["U_MAINTAINER"])
        await source._enqueue_reaction(self._reaction_event(user="U_OTHER"))
        assert not source._queue.empty()

    async def test_human_reaction_filtered_when_ignore_humans_true(self) -> None:
        source = self._make_source(ignore_bots=False, ignore_humans=True, bot_user_id="U_BOT")
        await source._enqueue_reaction(self._reaction_event(user="U_HUMAN"))
        assert source._queue.empty()

    async def test_own_bot_reaction_allowed_when_ignore_humans_true(self) -> None:
        source = self._make_source(ignore_bots=False, ignore_humans=True, bot_user_id="U_BOT")
        await source._enqueue_reaction(self._reaction_event(user="U_BOT"))
        assert not source._queue.empty()

    async def test_scoped_ignore_humans_not_applied_to_reaction_added(self) -> None:
        """ignore_humans: {events: [message]} doesn't scope to reaction_added, so a
        human reaction still fires — the config gap was filed for."""
        source = self._make_source(ignore_bots=False, ignore_humans={"events": ["message"]}, bot_user_id="U_BOT")
        await source._enqueue_reaction(self._reaction_event(user="U_HUMAN"))
        assert not source._queue.empty()

    async def test_scoped_ignore_humans_applied_to_reaction_added(self) -> None:
        """...but it does drop the human reaction when reaction_added is listed."""
        source = self._make_source(ignore_bots=False, ignore_humans={"events": ["reaction_added"]}, bot_user_id="U_BOT")
        await source._enqueue_reaction(self._reaction_event(user="U_HUMAN"))
        assert source._queue.empty()

    async def test_bot_user_id_none_does_not_filter_humans(self) -> None:
        """If auth.test failed and bot_user_id is None, human reactions still pass."""
        source = self._make_source(ignore_bots=True, bot_user_id=None)
        await source._enqueue_reaction(self._reaction_event(user="U_HUMAN"))
        assert not source._queue.empty()

    async def test_bot_user_id_none_does_not_filter_with_ignore_humans(self) -> None:
        """Same fail-open behavior for ignore_humans: if bot_user_id is unresolved, we
        can't tell our own reaction from anyone else's, so nothing gets dropped."""
        source = self._make_source(ignore_bots=False, ignore_humans=True, bot_user_id=None)
        await source._enqueue_reaction(self._reaction_event(user="U_HUMAN"))
        assert not source._queue.empty()

    async def test_reactions_filter_string_misconfiguration_passes_through(self) -> None:
        """filter.reactions as a bare string (YAML misconfiguration) logs a warning and is ignored."""
        source = self._make_source()
        source._filter = {**source._filter, "reactions": "eyes"}  # string, not list
        await source._enqueue_reaction(self._reaction_event(reaction="thumbsup"))
        assert not source._queue.empty()

    async def test_event_not_wanted_skipped(self) -> None:
        """reaction_added not in events_wanted → no enqueue."""
        source = self._make_source(events=["message"])
        await source._enqueue_reaction(self._reaction_event())
        assert source._queue.empty()

    async def test_enqueued_event_fields(self) -> None:
        source = self._make_source(reactions=["eyes"])
        await source._enqueue_reaction(self._reaction_event(reaction="eyes", channel="C99", user="U42", ts="9999.0"))
        ev = source._queue.get_nowait()
        assert ev.source_type == "slack"
        assert ev.event_type == "reaction_added"
        assert ev.scope_id == "C99"
        assert ev.user_id == "U42"
        assert ev.text == "eyes"
        assert ev.thread_id == "9999.0"
        assert ev.event_id == "9999.0"

    async def test_reactions_on_different_messages_get_distinct_event_id(self) -> None:
        """thread_id already differs per target message (no bot token here, so the
        thread-root lookup falls back to item.ts); event_id must track it too — a
        reaction's identity is the reaction's own event_ts."""
        source = self._make_source(reactions=None)
        await source._enqueue_reaction(self._reaction_event(channel="C1", ts="100.0"))
        await source._enqueue_reaction(self._reaction_event(channel="C1", ts="150.0"))

        first = source._queue.get_nowait()
        second = source._queue.get_nowait()
        assert first.thread_id != second.thread_id
        assert first.event_id != second.event_id


# ---------------------------------------------------------------------------
# SlackBoltEventSource — reaction thread-root resolution
# ---------------------------------------------------------------------------


class TestSlackReactionThreadRoot:
    """A reaction_added payload carries no thread_ts, only the reacted-to message's
    ``item.ts``. The source resolves the thread root over ``conversations.replies``
    so an in-thread reaction resumes that thread's conversation instead of keying a
    fresh one — and falls back to ``item.ts`` whenever that lookup can't answer."""

    ROOT_TS = "1000.0001"
    REPLY_TS = "1050.0002"

    def _make_source(self, *, bot_token: str | None = "xoxb-1") -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(
            type="slack",
            config={"channel_ids": ["C1"], "events": ["message", "thread_reply", "reaction_added"]},
            filter={"ignore_bots": True, "reactions": ["morning_glow"]},
        )
        source = SlackBoltEventSource(trigger, credentials={})
        source._bot_user_id = "U_BOT"
        source._bot_token = bot_token
        return source

    def _reaction_event(self, *, ts: str, reaction: str = "morning_glow") -> dict:
        return {
            "reaction": reaction,
            "item": {"channel": "C1", "ts": ts},
            "user": "U_HUMAN",
            "event_ts": "1099.0009",
        }

    def _client_cls(self, *, messages: Any = None, error: Exception | None = None):
        client = MagicMock()
        client.conversations_replies = AsyncMock(
            return_value={"messages": messages} if messages is not None else {},
            side_effect=error,
        )
        return MagicMock(return_value=client), client

    async def _enqueue(self, source: Any, event: dict, cls: Any) -> Any:
        with _fake_slack_web_sdk(cls):
            await source._enqueue_reaction(event)
        return source._queue.get_nowait() if not source._queue.empty() else None

    # -- tests --

    async def test_reaction_in_thread_resolves_to_thread_root(self) -> None:
        """Reacting to a reply inside a thread keys the thread, not the reply."""
        source = self._make_source()
        # conversations.replies leads with the thread parent.
        cls, client = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev.thread_id == self.ROOT_TS
        client.conversations_replies.assert_awaited_once_with(channel="C1", ts=self.REPLY_TS, limit=1)

    async def test_thread_key_matches_the_message_path_for_the_same_thread(self) -> None:
        """The whole point: the reaction's checkpoint key must be byte-identical to
        the key a message in that same thread produces, or the approval turn starts
        cold instead of resuming what it is approving."""
        source = self._make_source()
        cls, _ = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        reaction_ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)
        await source._process_event(
            {"channel": "C1", "ts": self.REPLY_TS, "thread_ts": self.ROOT_TS, "user": "U_HUMAN", "text": "hi"},
            event_type_hint="message",
        )
        message_ev = source._queue.get_nowait()

        assert event_thread_key(dataclasses.asdict(reaction_ev)) == event_thread_key(dataclasses.asdict(message_ev))
        assert event_thread_key(dataclasses.asdict(reaction_ev)) == f"slack:C1:{self.ROOT_TS}"

    async def test_reaction_on_top_level_message_keeps_its_own_ts(self) -> None:
        """A message with no replies comes back as itself, no thread_ts — already the root."""
        source = self._make_source()
        cls, _ = self._client_cls(messages=[{"ts": self.ROOT_TS}])

        ev = await self._enqueue(source, self._reaction_event(ts=self.ROOT_TS), cls)

        assert ev.thread_id == self.ROOT_TS

    async def test_reply_ordered_first_still_resolves_the_root(self) -> None:
        """Whichever message Slack leads with, its thread_ts is the root's ts."""
        source = self._make_source()
        cls, _ = self._client_cls(messages=[{"ts": self.REPLY_TS, "thread_ts": self.ROOT_TS}])

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev.thread_id == self.ROOT_TS

    async def test_lookup_error_falls_back_to_item_ts_and_still_dispatches(self) -> None:
        """Missing scope / deleted message / network error: log and use item.ts.
        A reaction must never fail closed."""
        source = self._make_source()
        cls, _ = self._client_cls(error=RuntimeError("missing_scope"))

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev is not None, "the reaction must still trigger a run"
        assert ev.thread_id == self.REPLY_TS

    async def test_lookup_timeout_falls_back_to_item_ts(self) -> None:
        source = self._make_source()
        client = MagicMock()

        async def _never(**kwargs: Any) -> dict:
            await asyncio.sleep(3600)
            return {}

        client.conversations_replies = _never
        cls = MagicMock(return_value=client)

        with patch("abt.watch.sources.slack._THREAD_ROOT_LOOKUP_TIMEOUT_SECONDS", 0.01):
            ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev.thread_id == self.REPLY_TS

    async def test_empty_messages_falls_back_to_item_ts(self) -> None:
        source = self._make_source()
        cls, _ = self._client_cls(messages=[])

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev.thread_id == self.REPLY_TS

    async def test_no_bot_token_skips_the_lookup(self) -> None:
        source = self._make_source(bot_token=None)
        cls, client = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev.thread_id == self.REPLY_TS
        client.conversations_replies.assert_not_awaited()

    async def test_event_id_stays_the_reactions_own_event_ts(self) -> None:
        """Only thread_id moves. event_id is the dedup key's per-occurrence identity,
        so add/remove/re-add stays three distinct events."""
        source = self._make_source()
        cls, _ = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS), cls)

        assert ev.event_id == "1099.0009"
        assert ev.event_id != ev.thread_id

    async def test_two_reactions_in_one_thread_share_a_key_but_not_an_event_id(self) -> None:
        """Two approvals on two different messages of the same thread resume the same
        conversation (same thread_id) while still deduping independently."""
        source = self._make_source()
        cls, _ = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        with _fake_slack_web_sdk(cls):
            first_event = self._reaction_event(ts=self.REPLY_TS)
            second_event = {**self._reaction_event(ts="1080.0003"), "event_ts": "1101.0011"}
            await source._enqueue_reaction(first_event)
            await source._enqueue_reaction(second_event)

        first = source._queue.get_nowait()
        second = source._queue.get_nowait()
        assert first.thread_id == second.thread_id == self.ROOT_TS
        assert first.event_id != second.event_id

    async def test_filtered_reaction_costs_no_api_call(self) -> None:
        """Resolution happens after the filters, so a reaction outside the allowlist
        never reaches Slack."""
        source = self._make_source()
        cls, client = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        ev = await self._enqueue(source, self._reaction_event(ts=self.REPLY_TS, reaction="thumbsup"), cls)

        assert ev is None
        client.conversations_replies.assert_not_awaited()

    async def test_bot_reaction_costs_no_api_call(self) -> None:
        source = self._make_source()
        cls, client = self._client_cls(messages=[{"ts": self.ROOT_TS, "thread_ts": self.ROOT_TS}])

        event = {**self._reaction_event(ts=self.REPLY_TS), "user": "U_BOT"}
        with _fake_slack_web_sdk(cls):
            await source._enqueue_reaction(event)

        assert source._queue.empty()
        client.conversations_replies.assert_not_awaited()


class TestWatchRunnerShutdown:
    """stop() must wake the reconcile loop immediately, not wait out the interval."""

    async def test_stop_interrupts_long_reconcile_interval(self) -> None:
        # Huge interval so a regression (bare asyncio.sleep) stays asleep ~forever.
        runner = WatchRunner(Path("/tmp/proj"), reconcile_interval=3600.0)

        with (
            patch.object(runner, "_reconcile", new_callable=AsyncMock),
            patch.object(runner, "_stop_all", new_callable=AsyncMock),
            patch.object(runner._sink, "drain", new_callable=AsyncMock),
        ):
            run_task = asyncio.create_task(runner.run())
            try:
                await asyncio.sleep(0.05)  # let the loop reach the interruptible wait
                await runner.stop()
                await asyncio.sleep(0.1)  # give the woken loop a tick to finish
                # The task must complete ON ITS OWN (not via cancellation). With the
                # bare-sleep regression it is still parked in sleep(3600) here.
                assert run_task.done(), "stop() did not wake the reconcile loop"
            finally:
                if not run_task.done():
                    run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)

        assert runner._running is False

    async def test_a_started_producer_has_console_logging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: ``run()`` takes ``abt.log`` before it sets up logging; the console must still be installed."""
        monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
        monkeypatch.delenv("ABT_LOG_LEVEL", raising=False)
        names = [None, "abt", "abt.watch"]
        saved = [(logging.getLogger(n), logging.getLogger(n).handlers[:], logging.getLogger(n).level) for n in names]
        for n in names:
            logging.getLogger(n).handlers.clear()
        runner = WatchRunner(Path("/tmp/proj"), reconcile_interval=3600.0)
        try:
            with (
                patch.object(runner, "_reconcile", new_callable=AsyncMock),
                patch.object(runner, "_stop_all", new_callable=AsyncMock),
                patch.object(runner._sink, "drain", new_callable=AsyncMock),
            ):
                run_task = asyncio.create_task(runner.run())
                await asyncio.sleep(0.05)
                await runner.stop()
                await asyncio.wait_for(run_task, timeout=2.0)

            consoles = [h for h in logging.getLogger().handlers if not isinstance(h, logging.FileHandler)]
            assert consoles, "the producer service would log nothing to its console"
            assert min(h.level for h in consoles) <= logging.INFO
        finally:
            for lg, handlers, level in saved:
                lg.handlers[:] = handlers
                lg.setLevel(level)

    async def test_stop_before_run_is_safe(self) -> None:
        """stop() with no loop yet (event not created) must not raise."""
        runner = WatchRunner(Path("/tmp/proj"))
        await runner.stop()  # _stop_event is None — should be a no-op
        assert runner._running is False

    async def test_running_resets_on_bare_cancellation(self) -> None:
        """A supervisor cancelling the run() task directly (not via stop()) —
        the SDK's own documented shutdown path — must still leave
        health_status() reporting running=false. run() catches CancelledError
        internally (cleanup, then a normal return) rather than re-raising, so
        the task itself completes without error."""
        runner = WatchRunner(Path("/tmp/proj"), reconcile_interval=3600.0)

        with (
            patch.object(runner, "_reconcile", new_callable=AsyncMock),
            patch.object(runner, "_stop_all", new_callable=AsyncMock),
            patch.object(runner._sink, "drain", new_callable=AsyncMock),
        ):
            run_task = asyncio.create_task(runner.run())
            await asyncio.sleep(0.05)  # let the loop reach the interruptible wait
            assert runner._running is True

            run_task.cancel()
            await run_task  # swallowed internally — completes normally, not cancelled

        assert runner._running is False


# ---------------------------------------------------------------------------
# WatchRunner — health status + reconcile failure tolerance
# ---------------------------------------------------------------------------


class TestWatchRunnerHealth:
    """Tests for health_status() reconcile-failure tolerance."""

    def _make_runner(self, *, max_reconcile_failures: int = 3) -> WatchRunner:
        return WatchRunner(Path("/tmp/proj"), max_reconcile_failures=max_reconcile_failures)

    async def test_health_payload_never_echoes_trigger_file_contents(self, tmp_path: Path) -> None:
        # A YAML parser quotes the offending source line in its message. The health port is unauthenticated,
        # so a credential pasted into a trigger file must not reach the payload.
        (tmp_path / "triggers").mkdir()
        (tmp_path / "triggers" / "bad.yaml").write_text(
            "name: t\nkind: schedule\nconfig: [x\n  api_token: " + "ghp_" + "0123456789abcdefghijABCDEFGHIJKLMNOP\n"
        )
        runner = WatchRunner(tmp_path)
        runner._running = True

        assert await runner._load_triggers() is None

        _code, payload = runner.health_status()
        assert "ghp_" not in repr(payload)
        assert payload["last_error"] == "trigger discovery failed: ParserError"

    def test_healthy_when_last_reconcile_ok(self) -> None:
        runner = self._make_runner()
        runner._running = True
        runner._last_reconcile_ok = True
        runner._last_reconcile_at = time.time()
        code, payload = runner.health_status()
        assert code == 200
        assert payload["healthy"] is True

    def test_healthy_with_failures_below_threshold(self) -> None:
        """Still healthy if failures < max_reconcile_failures."""
        runner = self._make_runner(max_reconcile_failures=3)
        runner._running = True
        runner._last_reconcile_ok = False
        runner._consecutive_reconcile_failures = 2
        runner._last_reconcile_at = time.time()
        code, payload = runner.health_status()
        assert code == 200
        assert payload["healthy"] is True
        assert payload["consecutive_reconcile_failures"] == 2

    def test_unhealthy_at_failure_threshold(self) -> None:
        """Unhealthy once failures reach max_reconcile_failures."""
        runner = self._make_runner(max_reconcile_failures=3)
        runner._running = True
        runner._last_reconcile_ok = False
        runner._consecutive_reconcile_failures = 3
        runner._last_reconcile_at = time.time()
        code, payload = runner.health_status()
        assert code == 503
        assert payload["healthy"] is False

    def test_unhealthy_when_not_running(self) -> None:
        runner = self._make_runner()
        runner._running = False
        runner._last_reconcile_ok = True
        runner._last_reconcile_at = time.time()
        code, _ = runner.health_status()
        assert code == 503

    def test_status_payload_exposes_dispatch_counters_and_last_error(self) -> None:
        """/status payload surfaces dispatch counts + last error for queryable liveness."""
        runner = self._make_runner()
        runner._running = True
        runner._last_reconcile_ok = True
        runner._last_reconcile_at = time.time()
        runner._last_error = "boom"
        runner._sink._dispatched = 5
        runner._sink._ok = 4
        runner._sink._failed = 1
        _, payload = runner.health_status()
        assert payload["dispatched"] == 5
        assert payload["ok"] == 4
        assert payload["failed"] == 1
        assert payload["last_error"] == "boom"

    async def test_reconcile_resets_failure_counter_on_success(self) -> None:
        """A successful reconcile resets the failure counter and clears a stale last_error."""
        runner = self._make_runner()
        runner._consecutive_reconcile_failures = 2
        runner._last_error = "compile failed: transient"

        fake_triggers = {"wf": TriggerConfig(type="slack", config={"events": ["message"]})}
        with patch.object(runner, "_load_triggers", AsyncMock(return_value=fake_triggers)):
            with patch.object(runner, "_start_source", new_callable=AsyncMock):
                await runner._reconcile()

        assert runner._consecutive_reconcile_failures == 0
        assert runner._last_reconcile_ok is True
        # Recovery must clear the latched error so /status stops reporting it.
        assert runner._last_error is None

    async def test_reconcile_emits_heartbeat_metric(self, caplog: pytest.LogCaptureFixture) -> None:
        """Every reconcile emits a [WATCH_METRIC] heartbeat gauge (alertable without polling)."""
        runner = self._make_runner()
        with (
            caplog.at_level(logging.INFO, logger="abt.watch.metrics"),
            patch.object(runner, "_load_triggers", AsyncMock(return_value=None)),
        ):
            await runner._reconcile()
        metrics = [r.getMessage() for r in caplog.records if "[WATCH_METRIC]" in r.getMessage()]
        assert any('"event":"heartbeat"' in m and '"healthy":false' in m for m in metrics)

    async def test_reconcile_increments_failure_counter_on_error(self) -> None:
        """A failed reconcile (None returned) increments the counter."""
        runner = self._make_runner()
        runner._consecutive_reconcile_failures = 1

        with patch.object(runner, "_load_triggers", AsyncMock(return_value=None)):
            await runner._reconcile()

        assert runner._consecutive_reconcile_failures == 2
        assert runner._last_reconcile_ok is False


# ---------------------------------------------------------------------------
# SlackBoltEventSource — socket-mode warning
# ---------------------------------------------------------------------------


class TestSlackSocketModeWarning:
    """Tests for the socket-mode-required warning in SlackBoltEventSource.start()."""

    def _make_slack_source(self, events: list[str]) -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(
            type="slack",
            config={"events": events, "channel_ids": []},
            filter={},
        )
        return SlackBoltEventSource(trigger, credentials={"bot_token": "xoxb-fake"})

    async def _start_with_mocks(self, source: Any) -> list[str]:
        """Start source with slack_bolt mocked out; return warning message strings."""
        mock_app = MagicMock()
        mock_app.event = lambda name: lambda fn: fn
        mock_bolt_module = MagicMock()
        mock_bolt_module.AsyncApp = MagicMock(return_value=mock_app)

        with (
            patch.dict("sys.modules", {"slack_bolt": MagicMock(), "slack_bolt.app.async_app": mock_bolt_module}),
            patch.object(source, "_resolve_bot_user_id", new_callable=AsyncMock, return_value="UBOT"),
            patch("abt.watch.sources.slack.logger") as mock_logger,
        ):
            await source.start()
            return [str(c) for c in mock_logger.warning.call_args_list]

    async def test_warns_when_socket_only_event_without_app_token(self) -> None:
        """reaction_added/app_mention without app_token logs a specific warning."""
        source = self._make_slack_source(["reaction_added"])
        warning_calls = await self._start_with_mocks(source)
        assert any("Socket Mode" in c and "reaction_added" in c for c in warning_calls)

    async def test_no_socket_mode_warning_for_message_only(self) -> None:
        """message-only events without app_token get a generic warning, not the socket-mode one."""
        source = self._make_slack_source(["message"])
        warning_calls = await self._start_with_mocks(source)
        assert not any("Socket Mode" in c and "reaction_added" in c for c in warning_calls)
        assert any("poll" in c.lower() or "socket" in c.lower() for c in warning_calls)


class TestWatchCommandCLI:
    """CLI option-parsing smoke tests for ``abt watch run``.

    Guards against signature regressions (e.g. a decorator attaching no Click
    options while the handler declares required params → TypeError on invoke).
    """

    def _invoke(self, args: list[str]):
        from click.testing import CliRunner

        from abt.cli.watch.run import run_command

        # Stop the runner immediately so the command returns without entering
        # the real reconcile loop; we only exercise option parsing + setup.
        fake_runner = MagicMock()
        fake_runner.run = AsyncMock(return_value=None)
        fake_runner.stop = AsyncMock(return_value=None)

        with (
            patch("abt.watch.runner.WatchRunner", return_value=fake_runner) as ctor,
            patch("abt.cli.watch.run.cli_file_log_capture"),
            patch("abt.cli.watch.run.resolve_workspace_base", return_value=Path(".")),
        ):
            result = CliRunner().invoke(run_command, args)
        return result, ctor

    def test_requires_selector_or_all(self) -> None:
        result, _ = self._invoke([])
        assert result.exit_code != 0
        assert "--all" in result.output

    def test_parses_options_without_type_error(self) -> None:
        result, ctor = self._invoke(["--all"])
        assert result.exit_code == 0, result.output
        assert ctor.called

    def test_tags_alone_accepted_without_all_or_entrypoints(self) -> None:
        """``--tags`` is a bounded selection on its own — doesn't require ``--all`` too."""
        result, ctor = self._invoke(["--tags", "team:infra"])
        assert result.exit_code == 0, result.output
        assert ctor.called
        assert ctor.call_args.kwargs["tag_filter"] == ["team:infra"]
        assert ctor.call_args.kwargs["entrypoint_selectors"] is None

    def test_debug_flag_accepted(self) -> None:
        result, ctor = self._invoke(["--all", "--debug"])
        assert result.exit_code == 0, result.output
        assert ctor.called


# ---------------------------------------------------------------------------
# WatchRunner — stream source restart / backoff behavior
# ---------------------------------------------------------------------------


class TestWatchRunnerStreamRestart:
    """_stream_source retries with backoff then drops the source on max failures."""

    async def test_first_error_triggers_sleep_and_reschedule(self) -> None:
        """First stream error sleeps with backoff and spawns a new task."""
        runner = WatchRunner(Path("/tmp/proj"), reconcile_interval=60.0)
        runner._running = True

        async def _broken_stream():
            raise RuntimeError("connection reset")
            yield

        source = MagicMock()
        source.stream = _broken_stream
        source.stop = AsyncMock()

        runner._active_sources["wf"] = source
        runner._active_triggers["wf"] = TriggerConfig()
        runner._active_configs["wf"] = "hash"

        spawned: list = []

        with (
            patch("abt.watch.runner.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch("abt.watch.runner.asyncio.create_task", side_effect=lambda c, **_: spawned.append(c) or MagicMock()),
        ):
            await runner._stream_source("wf", source)

        mock_sleep.assert_awaited_once()
        assert mock_sleep.call_args.args[0] == 5.0  # delay = 5 * 2^0
        assert len(spawned) == 1
        assert runner._source_restart_counts["wf"] == 1
        spawned[0].close()  # clean up unawaited coroutine

    async def test_drops_source_on_max_restarts_and_calls_stop(self) -> None:
        """On max rapid restarts the source is stopped and removed from active tracking."""
        from abt.watch.runner import _MAX_RAPID_RESTARTS

        runner = WatchRunner(Path("/tmp/proj"), reconcile_interval=60.0)
        runner._running = True
        runner._source_restart_counts["wf"] = _MAX_RAPID_RESTARTS  # already maxed

        source = MagicMock()

        async def _broken():
            raise RuntimeError("still broken")
            yield

        source.stream = _broken
        source.stop = AsyncMock()

        runner._active_sources["wf"] = source
        runner._active_triggers["wf"] = TriggerConfig()
        runner._active_configs["wf"] = "hash"

        await runner._stream_source("wf", source)

        source.stop.assert_awaited_once()
        assert "wf" not in runner._active_sources
        assert "wf" not in runner._active_triggers
        assert "wf" not in runner._source_restart_counts

    async def test_restart_counter_cleared_on_success(self) -> None:
        """A successfully received event resets the restart counter."""
        runner = WatchRunner(Path("/tmp/proj"))
        runner._running = True
        runner._source_restart_counts["wf"] = 2

        async def _one_event():
            yield TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts")
            runner._running = False  # stop after first event

        source = MagicMock()
        source.stream = _one_event

        with patch.object(runner._sink, "submit", new_callable=AsyncMock):
            await runner._stream_source("wf", source)

        assert runner._source_restart_counts.get("wf") == 0


class TestWatchRunnerDedupKeyScopedPerWorkflow:
    """Regression: the dedup key must include workflow_name.

    Pre-existing bug (inherited from the old EventDispatcher.handle(), not
    introduced by the DispatchRequest rework): the key was
    f"{source_type}:{scope_id}:{thread_id}" with no workflow dimension.
    Two different workflows both triggered off the same channel/thread (e.g.
    two independent Slack automations on #general, or two GitHub workflows
    watching the same repo/PR) would silently suppress each other — whichever
    fired second within the cooldown window was dropped as a "duplicate" of
    a completely unrelated workflow's dispatch. This is more consequential in
    distributed mode (`abt watch produce`): the dedup check now gates whether a
    request reaches the queue AT ALL, backed by Redis across the whole
    trigger-plane fleet, not just one in-memory dict in one process.
    """

    async def test_same_channel_thread_different_workflows_both_dispatch(self) -> None:
        runner = WatchRunner(Path("/tmp/proj"))
        runner._running = True
        runner._active_triggers["wf_a"] = TriggerConfig()
        runner._active_triggers["wf_b"] = TriggerConfig()

        # Identical scope_id/thread_id, only the workflow differs.
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")

        async def _one_event():
            yield event

        source_a = MagicMock()
        source_a.stream = _one_event
        source_b = MagicMock()
        source_b.stream = _one_event

        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)

        with patch.object(runner._sink, "submit", side_effect=fake_submit):
            await runner._stream_source("wf_a", source_a)
            await runner._stream_source("wf_b", source_b)

        # Both must have dispatched — neither was suppressed as a "duplicate"
        # of the other despite sharing scope_id/thread_id.
        assert [r.selector for r in submitted] == ["wf_a", "wf_b"]
        assert submitted[0].dedup_key != submitted[1].dedup_key
        assert submitted[0].dedup_key.startswith("wf_a:")
        assert submitted[1].dedup_key.startswith("wf_b:")

    async def test_same_workflow_same_channel_thread_still_deduped(self) -> None:
        """The cooldown itself must still work — only the cross-workflow leak is fixed."""
        runner = WatchRunner(Path("/tmp/proj"), cooldown_seconds=10.0)
        runner._running = True
        runner._active_triggers["wf_a"] = TriggerConfig()

        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="ts1")

        async def _two_identical_events():
            yield event
            yield event

        source = MagicMock()
        source.stream = _two_identical_events

        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)

        with patch.object(runner._sink, "submit", side_effect=fake_submit):
            await runner._stream_source("wf_a", source)

        assert len(submitted) == 1  # second, identical event within cooldown is still suppressed


class TestWatchRunnerDedupKeyIncludesEventId:
    """Regression: the dedup key must include event_id, not just thread_id.

    Bug: two distinct @bot mentions posted in the same Slack thread within the
    cooldown window shared an identical dedup_key (thread_id is the *thread's*
    identity — the parent ts — and repeats for every reply in it), so the
    second, legitimate mention was silently dropped as a "duplicate". A
    reaction on a different message in the same thread was unaffected because
    reactions key thread_id off the reacted-to message's own ts, not the
    thread's. See sources/slack.py's event_id population and this dedup_key
    formula in WatchRunner._stream_source.
    """

    async def test_two_distinct_events_same_thread_both_dispatch(self) -> None:
        runner = WatchRunner(Path("/tmp/proj"))
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()

        # Same thread_id (same Slack thread), different event_id (different
        # message) — models two @bot mentions in one thread.
        first = TriggerEvent(
            source_type="slack", event_type="app_mention", scope_id="C1", thread_id="100.0", event_id="100.0"
        )
        second = TriggerEvent(
            source_type="slack", event_type="thread_reply", scope_id="C1", thread_id="100.0", event_id="101.5"
        )

        async def _two_events():
            yield first
            yield second

        source = MagicMock()
        source.stream = _two_events

        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)

        with patch.object(runner._sink, "submit", side_effect=fake_submit):
            await runner._stream_source("wf", source)

        assert len(submitted) == 2  # neither in-thread mention was dropped
        assert submitted[0].dedup_key != submitted[1].dedup_key

    async def test_failed_submit_releases_the_dedup_claim(self) -> None:
        """A request that never reached the sink must not leave its key claimed: the
        redelivered event would otherwise be dropped as a duplicate of nothing."""
        runner = WatchRunner(Path("/tmp/proj"), cooldown_seconds=10.0)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        event = TriggerEvent(source_type="slack", event_type="app_mention", scope_id="C1", thread_id="1", event_id="1")

        async def _twice():
            yield event
            yield event

        source = MagicMock()
        source.stream = _twice
        submitted: list[DispatchRequest] = []
        calls = 0

        async def flaky_submit(request: DispatchRequest) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("redis down")
            submitted.append(request)

        with patch.object(runner._sink, "submit", side_effect=flaky_submit):
            await runner._stream_source("wf", source)

        assert len(submitted) == 1

    async def test_redelivered_identical_event_still_deduped(self) -> None:
        """The cooldown's own reason for existing must keep working: the exact
        same event (same thread_id AND event_id) delivered twice is still one
        dispatch, not two."""
        runner = WatchRunner(Path("/tmp/proj"), cooldown_seconds=10.0)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()

        event = TriggerEvent(
            source_type="slack", event_type="app_mention", scope_id="C1", thread_id="100.0", event_id="100.0"
        )

        async def _redelivered():
            yield event
            yield event

        source = MagicMock()
        source.stream = _redelivered

        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)

        with patch.object(runner._sink, "submit", side_effect=fake_submit):
            await runner._stream_source("wf", source)

        assert len(submitted) == 1


class TestWatchRunnerProgressWiring:
    """_stream_source wires SlackBoltEventSource.start_progress -> DispatchRequest.on_complete,
    but only when the sink actually executes locally (LocalExecutor)."""

    def _make_slack_source(self, *, config: dict[str, Any] | None = None, credentials: str | None = None) -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(type="slack", credentials=credentials, config=config or {"progress": True})
        source = SlackBoltEventSource(trigger, credentials={})
        source._bot_token = "xoxb-1"
        return source

    async def _run_and_capture(self, runner: WatchRunner, source: Any, event: TriggerEvent) -> list[DispatchRequest]:
        async def _one_event():
            yield event

        source.stream = _one_event
        submitted: list[DispatchRequest] = []

        async def fake_submit(request: DispatchRequest) -> None:
            submitted.append(request)

        with patch.object(runner._sink, "submit", side_effect=fake_submit):
            await runner._stream_source("wf", source)
        return submitted

    async def test_local_executor_sink_wires_on_complete(self) -> None:
        """The bug this guards: on_complete must be populated so LocalExecutor can
        clear the indicator once the workflow finishes."""
        runner = WatchRunner(Path("/tmp/proj"))
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source()
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        finish = AsyncMock()
        with patch.object(
            source, "start_progress", AsyncMock(return_value=MagicMock(finish=finish))
        ) as mock_start_progress:
            submitted = await self._run_and_capture(runner, source, event)

        assert len(submitted) == 1
        assert submitted[0].on_complete is finish
        assert submitted[0].progress is None
        # Every request runs in this process, so the thread-status count stays in this process too.
        mock_start_progress.assert_awaited_once_with(event, status_refs=runner._local_status_refs, owner="wf")

    async def test_queue_publisher_sink_starts_progress_and_ships_wire_data(self) -> None:
        """Regression: abt watch produce must start the indicator, because on_complete can't
        cross the queue. It must describe it as plain data, so the `consume`
        process that runs the workflow can clear it."""
        from abt.watch.queue import QueuePublisherSink

        queue_sink = MagicMock(spec=QueuePublisherSink)
        runner = WatchRunner(Path("/tmp/proj"), sink=queue_sink)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source(config={"progress": True, "progress_reaction": "eyes"}, credentials="slack")
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        handle = MagicMock(settled=AsyncMock(return_value=frozenset({"status", "reaction"})))
        with patch.object(source, "start_progress", AsyncMock(return_value=handle)) as mock_start_progress:
            submitted = await self._run_and_capture(runner, source, event)

        mock_start_progress.assert_awaited_once_with(event, status_refs=queue_sink.queue, owner="wf")
        handle.settled.assert_awaited_once()
        assert submitted[0].on_complete is None
        assert submitted[0].progress == {
            "credentials": "slack",
            "status": True,
            "status_text": "is working on it…",
            "reaction": "eyes",
        }
        assert submitted[0].to_wire()["progress"] == submitted[0].progress

    async def test_failed_publish_clears_the_indicator_it_just_set(self) -> None:
        """Nothing will ever run a request that never reached the queue, so nothing else would clear it."""
        from abt.watch.queue import QueuePublisherSink

        queue_sink = MagicMock(spec=QueuePublisherSink)
        queue_sink.submit = AsyncMock(side_effect=RuntimeError("redis down"))
        runner = WatchRunner(Path("/tmp/proj"), sink=queue_sink)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source()
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        async def _one_event():
            yield event

        source.stream = _one_event
        finish = AsyncMock()
        with patch.object(
            source,
            "start_progress",
            AsyncMock(return_value=MagicMock(finish=finish, settled=AsyncMock(return_value=frozenset({"status"})))),
        ):
            await runner._stream_source("wf", source)

        finish.assert_awaited_once()

    async def test_rejected_publish_logs_error_and_emits_metric(self, caplog: pytest.LogCaptureFixture) -> None:
        from abt.watch.queue import QueuePublisherSink

        queue = MagicMock()
        queue.publish = AsyncMock(side_effect=RuntimeError("redis down"))
        runner = WatchRunner(Path("/tmp/proj"), sink=QueuePublisherSink(queue))
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source()
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        async def _one_event():
            yield event

        source.stream = _one_event
        with (
            caplog.at_level(logging.INFO),
            patch.object(source, "start_progress", AsyncMock(return_value=None)),
        ):
            await runner._stream_source("wf", source)

        dropped = [r for r in caplog.records if "event dropped" in r.getMessage()]
        assert dropped
        assert dropped[0].levelno >= logging.ERROR
        metrics = [r.getMessage() for r in caplog.records if '"event":"submit_failed"' in r.getMessage()]
        assert len(metrics) == 1
        assert '"source_type":"slack"' in metrics[0]

    async def test_health_flips_after_consecutive_publish_failures_and_recovers(self) -> None:
        from abt.watch.queue import MAX_CONSECUTIVE_QUEUE_FAILURES, QueuePublisherSink

        queue = MagicMock()
        queue.publish = AsyncMock(side_effect=RuntimeError("redis down"))
        sink = QueuePublisherSink(queue)
        runner = WatchRunner(Path("/tmp/proj"), sink=sink)
        runner._running = True
        request = _request_from_event(
            TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0"), workflow_name="wf"
        )

        for _ in range(MAX_CONSECUTIVE_QUEUE_FAILURES - 1):
            with pytest.raises(RuntimeError):
                await sink.submit(request)
        assert runner.health_status()[0] == 200

        with pytest.raises(RuntimeError):
            await sink.submit(request)
        code, payload = runner.health_status()
        assert code == 503
        assert payload["consecutive_publish_failures"] == MAX_CONSECUTIVE_QUEUE_FAILURES

        queue.publish = AsyncMock(return_value="1-0")
        await sink.submit(request)
        code, payload = runner.health_status()
        assert code == 200
        assert payload["consecutive_publish_failures"] == 0
        assert payload["last_successful_publish_at"] is not None

    async def test_idle_producer_returns_to_healthy_once_failures_are_stale(self) -> None:
        """A producer only touches the queue when an event arrives, so a recovered queue must not keep it 503."""
        from abt.watch import queue as queue_module
        from abt.watch.queue import MAX_CONSECUTIVE_QUEUE_FAILURES, QueuePublisherSink

        queue = MagicMock()
        queue.publish = AsyncMock(side_effect=RuntimeError("redis down"))
        sink = QueuePublisherSink(queue)
        runner = WatchRunner(Path("/tmp/proj"), sink=sink)
        runner._running = True
        request = _request_from_event(
            TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0"), workflow_name="wf"
        )
        for _ in range(MAX_CONSECUTIVE_QUEUE_FAILURES):
            with pytest.raises(RuntimeError):
                await sink.submit(request)
        assert runner.health_status()[0] == 503

        later = time.monotonic() + queue_module._STREAK_FRESH_SECONDS + 1
        with patch.object(queue_module.time, "monotonic", return_value=later):
            assert runner.health_status()[0] == 200

    async def test_queue_publish_waits_for_the_set_to_land(self) -> None:
        """Regression: a worker can finish a request instantly (e.g. a dispatch that fails at once),
        and its clear would then reach Slack before a still-pending set, leaving the indicator
        stuck. The request must not be published until the producer's set has landed."""
        from abt.watch.queue import QueuePublisherSink
        from abt.watch.sources._slack_progress import InProcessStatusRefs

        set_landed = asyncio.Event()

        async def _slow_set(*_args: Any, **_kwargs: Any) -> dict:
            await asyncio.sleep(0.05)
            set_landed.set()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _slow_set
        landed_at_publish: list[bool] = []

        queue_sink = MagicMock(spec=QueuePublisherSink)
        queue_sink.queue = InProcessStatusRefs()
        published: list[DispatchRequest] = []

        async def _record(request: DispatchRequest) -> None:
            landed_at_publish.append(set_landed.is_set())
            published.append(request)

        queue_sink.submit = AsyncMock(side_effect=_record)
        runner = WatchRunner(Path("/tmp/proj"), sink=queue_sink)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source(config={"progress": True})
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        async def _one_event():
            yield event

        source.stream = _one_event
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)

        assert landed_at_publish == [True]
        assert [r.progress for r in published] == [
            {"credentials": None, "status": True, "status_text": "is working on it…", "reaction": None}
        ]

    async def test_local_executor_does_not_wait_for_the_set(self) -> None:
        """`abt watch run` stays fire-and-forget: its finish() awaits the set itself, so waiting here
        would only put a Slack round trip into the event stream."""
        runner = WatchRunner(Path("/tmp/proj"))
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source()
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        handle = MagicMock(finish=AsyncMock(), settled=AsyncMock())
        with patch.object(source, "start_progress", AsyncMock(return_value=handle)):
            await self._run_and_capture(runner, source, event)

        handle.settled.assert_not_awaited()

    async def test_non_slack_source_publishes_normally_through_the_queue_sink(self) -> None:
        """Regression: `produce` is the topology GitHub/Jira/cron triggers run in too. A non-Slack source
        has no progress support, and must still be published, with no `progress` and no attribute error."""
        runner, queue_sink = self._queue_runner()
        source = MagicMock()
        event = TriggerEvent(source_type="github", event_type="pr_opened", scope_id="owner/repo", thread_id="42")

        async def _one_event():
            yield event

        source.stream = _one_event
        await runner._stream_source("wf", source)

        queue_sink.submit.assert_awaited_once()
        assert queue_sink.submit.await_args.args[0].progress is None
        source.start_progress.assert_not_called()
        source.progress_wire.assert_not_called()

    async def test_a_sink_that_cannot_clear_gets_no_indicator(self) -> None:
        """Only a LocalExecutor (callback) and a QueuePublisherSink (wire data) have a way to clear one;
        a custom Sink that does neither would be left with a stuck indicator, as before this feature."""
        custom_sink = MagicMock()
        runner = WatchRunner(Path("/tmp/proj"), sink=custom_sink)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = self._make_slack_source(config={"progress": True, "progress_reaction": "eyes"})
        event = TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

        with patch.object(source, "start_progress", AsyncMock()) as mock_start_progress:
            submitted = await self._run_and_capture(runner, source, event)

        mock_start_progress.assert_not_awaited()
        assert submitted[0].on_complete is None
        assert submitted[0].progress is None

    def _queue_runner(self) -> tuple[WatchRunner, Any]:
        from abt.watch.queue import QueuePublisherSink
        from abt.watch.sources._slack_progress import InProcessStatusRefs

        queue_sink = MagicMock(spec=QueuePublisherSink)
        queue_sink.submit = AsyncMock()
        queue_sink.queue = InProcessStatusRefs()
        runner = WatchRunner(Path("/tmp/proj"), sink=queue_sink)
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        return runner, queue_sink

    @staticmethod
    def _slack_event() -> TriggerEvent:
        return TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0")

    async def test_a_late_set_is_published_without_an_indicator_and_cleared_by_the_producer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: Slack slower than the settle bound. The request must carry no `progress` (a
        consumer clear could beat the set), and the producer clears the late set itself."""
        from abt.watch.sources import _slack_progress

        monkeypatch.setattr(_slack_progress, "_SETTLE_TIMEOUT_SECONDS", 0.01)
        release = asyncio.Event()
        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            if json["status"]:
                await release.wait()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        runner, queue_sink = self._queue_runner()
        source = self._make_slack_source(config={"progress": True})

        async def _one_event():
            yield self._slack_event()

        source.stream = _one_event
        # On a timer, not after the assertions: if the fix regresses, the run must fail, not wait
        # forever on a set that only the test's own flow would release.
        asyncio.get_running_loop().call_later(0.1, release.set)
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)
            published = queue_sink.submit.await_args.args[0]
            assert published.progress is None
            await asyncio.wait_for(asyncio.gather(*_slack_progress._PENDING), timeout=1.0)

        assert statuses == ["is working on it…", ""]

    async def test_a_failed_add_is_not_described_so_no_consumer_removes_it(self) -> None:
        """Regression: another workflow already added the emoji (`already_reacted`), so this request's add
        failed. Shipping `reaction: eyes` would make its consumer remove that other workflow's indicator."""
        client = MagicMock()
        client.api_call = AsyncMock(return_value={"ok": True})
        client.reactions_add = AsyncMock(side_effect=RuntimeError("already_reacted"))
        runner, queue_sink = self._queue_runner()
        source = self._make_slack_source(config={"progress": True, "progress_reaction": "eyes"}, credentials="slack")

        async def _one_event():
            yield self._slack_event()

        source.stream = _one_event
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)

        assert queue_sink.submit.await_args.args[0].progress == {
            "credentials": "slack",
            "status": True,
            "status_text": "is working on it…",
            "reaction": None,
        }

    async def test_cancellation_while_the_set_is_pending_cleans_up(self) -> None:
        """Regression: a reload or stop cancels the stream task during the settle wait. Nothing is published,
        so the dedup claim must be released and the indicator cleared (once its set has landed)."""
        from abt.sources.registry import format_thread_key

        release = asyncio.Event()
        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            if json["status"]:
                await release.wait()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        runner, queue_sink = self._queue_runner()
        released = asyncio.Event()
        release_claim = runner._dedup.release

        async def _slow_release(*args: Any) -> None:
            await asyncio.sleep(0.05)
            await release_claim(*args)
            released.set()

        runner._dedup.release = _slow_release
        source = self._make_slack_source(config={"progress": True})

        async def _one_event():
            yield self._slack_event()
            await asyncio.Event().wait()  # a live source keeps streaming; the cancel lands here

        source.stream = _one_event
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            task = asyncio.create_task(runner._stream_source("wf", source))
            await asyncio.sleep(0.05)  # now blocked in settled(), set still pending
            task.cancel()
            release.set()
            await asyncio.wait_for(task, timeout=1.0)
            # The stream task must not return before the cleanup it spawned has finished.
            assert released.is_set()

        queue_sink.submit.assert_not_awaited()
        assert statuses == ["is working on it…", ""]
        key = f"wf:{format_thread_key('slack', 'C1', '1.0')}:1.0"
        assert await runner._dedup.claim(key) is not None  # the claim was released

    async def test_cancellation_mid_publish_leaves_the_claim_and_indicator_alone(self) -> None:
        """Regression: `submit()` can be cancelled after the entry was accepted by Redis. Releasing the claim
        would then allow a duplicate, and clearing would drop the indicator of a request a worker will run."""
        from abt.sources.registry import format_thread_key

        in_submit = asyncio.Event()

        async def _hang(_request: DispatchRequest) -> None:
            in_submit.set()
            await asyncio.Event().wait()

        runner, queue_sink = self._queue_runner()
        queue_sink.submit = AsyncMock(side_effect=_hang)
        source = self._make_slack_source(config={"progress": True})

        async def _one_event():
            yield self._slack_event()

        source.stream = _one_event
        finish = AsyncMock()
        handle = MagicMock(finish=finish, settled=AsyncMock(return_value=frozenset({"status"})))
        with patch.object(source, "start_progress", AsyncMock(return_value=handle)):
            task = asyncio.create_task(runner._stream_source("wf", source))
            await asyncio.wait_for(in_submit.wait(), timeout=1.0)
            task.cancel()
            await asyncio.wait_for(task, timeout=1.0)

        finish.assert_not_awaited()
        key = f"wf:{format_thread_key('slack', 'C1', '1.0')}:1.0"
        assert await runner._dedup.claim(key) is None  # still held

    async def test_a_late_set_followed_by_a_failed_publish_clears_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Regression: settled() clears a late set in the background and the failed publish clears again."""
        from abt.watch.sources import _slack_progress

        monkeypatch.setattr(_slack_progress, "_SETTLE_TIMEOUT_SECONDS", 0.01)
        release = asyncio.Event()
        statuses: list[str] = []

        async def _api_call(_method: str, *, json: dict) -> dict:
            statuses.append(json["status"])
            if json["status"]:
                await release.wait()
            return {"ok": True}

        client = MagicMock()
        client.api_call = _api_call
        runner, queue_sink = self._queue_runner()
        queue_sink.submit = AsyncMock(side_effect=RuntimeError("redis down"))
        source = self._make_slack_source(config={"progress": True})

        async def _one_event():
            yield self._slack_event()

        source.stream = _one_event
        asyncio.get_running_loop().call_later(0.1, release.set)
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)
            await asyncio.wait_for(asyncio.gather(*_slack_progress._PENDING), timeout=1.0)

        assert statuses == ["is working on it…", ""]

    async def test_a_burst_of_events_does_not_queue_behind_slack(self) -> None:
        """Regression: waiting for each set inside the stream loop would add one Slack round trip per event
        to the last one. Every event must be published, with its own descriptor, in about one round trip."""
        count = 100

        async def _slow_set(*_args: Any, **_kwargs: Any) -> dict:
            await asyncio.sleep(0.05)
            return {"ok": True}

        client = MagicMock()
        client.api_call = _slow_set
        runner, queue_sink = self._queue_runner()
        source = self._make_slack_source(config={"progress": True})

        async def _burst():
            for i in range(count):
                yield TriggerEvent(
                    source_type="slack", event_type="message", scope_id="C1", thread_id=f"{i}.0", event_id=f"{i}.0"
                )

        source.stream = _burst
        loop = asyncio.get_running_loop()
        started = loop.time()
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)
        elapsed = loop.time() - started

        published = [call.args[0] for call in queue_sink.submit.await_args_list]
        assert sorted(r.event["event_id"] for r in published) == sorted(f"{i}.0" for i in range(count))
        assert len({r.dedup_key for r in published}) == count
        assert all(
            r.progress == {"credentials": None, "status": True, "status_text": "is working on it…", "reaction": None}
            for r in published
        )
        assert elapsed < count * 0.05 / 2  # serial would be 5s

    async def test_a_slow_set_does_not_let_a_later_message_overtake_it(self) -> None:
        """Regression: hand-offs run off the stream loop, so the first event's slow Slack set must not let
        the second reach the stream first. Same-thread runs are serialised by publish order on the worker."""
        sets = 0

        async def _first_set_is_slow(_method: str, *, json: dict) -> dict:
            nonlocal sets
            if json["status"]:
                sets += 1
                if sets == 1:
                    await asyncio.sleep(0.1)
            return {"ok": True}

        client = MagicMock()
        client.api_call = _first_set_is_slow
        runner, queue_sink = self._queue_runner()
        source = self._make_slack_source(config={"progress": True})

        async def _two_in_one_thread():
            for ts in ("1.0", "1.1"):
                yield TriggerEvent(
                    source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id=ts
                )

        source.stream = _two_in_one_thread
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)

        order = [call.args[0].event["event_id"] for call in queue_sink.submit.await_args_list]
        assert order == ["1.0", "1.1"]

    async def test_progress_disabled_publishes_before_the_next_event_is_read(self) -> None:
        """A Slack trigger without `progress` keeps the direct awaited publish: no background hand-off that
        could publish later than the stream moves on."""
        runner, queue_sink = self._queue_runner()
        source = self._make_slack_source(config={"progress": False})
        published_when_resumed: list[int] = []

        async def _two_events():
            for ts in ("1.0", "2.0"):
                yield TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id=ts, event_id=ts)
                published_when_resumed.append(queue_sink.submit.await_count)

        source.stream = _two_events
        await runner._stream_source("wf", source)

        assert published_when_resumed == [1, 2]

    async def test_an_event_without_an_indicator_does_not_overtake_one_still_settling(self) -> None:
        """Regression: with `progress` on, an event that starts no indicator (no thread to put a status on)
        is published directly, and must still queue behind the earlier event whose set is slow."""
        sets = 0

        async def _first_set_is_slow(_method: str, *, json: dict) -> dict:
            nonlocal sets
            if json["status"]:
                sets += 1
                if sets == 1:
                    await asyncio.sleep(0.1)
            return {"ok": True}

        client = MagicMock()
        client.api_call = _first_set_is_slow
        runner, queue_sink = self._queue_runner()
        source = self._make_slack_source(config={"progress": True})

        async def _with_then_without_a_thread():
            yield TriggerEvent(
                source_type="slack", event_type="message", scope_id="C1", thread_id="1.0", event_id="1.0"
            )
            yield TriggerEvent(source_type="slack", event_type="message", scope_id="C1", thread_id=None, event_id="2.0")

        source.stream = _with_then_without_a_thread
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            await runner._stream_source("wf", source)

        order = [call.args[0].event["event_id"] for call in queue_sink.submit.await_args_list]
        assert order == ["1.0", "2.0"]

    async def test_a_stuck_publish_applies_backpressure_instead_of_piling_up_tasks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: hand-offs publish in order, so while Redis is stuck each event would otherwise add
        a waiting task without bound. Past the cap the stream loop must stop reading events."""
        from abt.watch import runner as runner_module

        monkeypatch.setattr(runner_module, "_MAX_PENDING_HAND_OFFS", 3)
        stuck = asyncio.Event()
        client = MagicMock()
        client.api_call = AsyncMock(return_value={"ok": True})
        runner, queue_sink = self._queue_runner()

        async def _blocked(_request: DispatchRequest) -> None:
            await stuck.wait()

        queue_sink.submit = AsyncMock(side_effect=_blocked)
        source = self._make_slack_source(config={"progress": True})
        read = 0

        async def _many():
            nonlocal read
            for i in range(20):
                read += 1
                yield TriggerEvent(
                    source_type="slack", event_type="message", scope_id="C1", thread_id=f"{i}.0", event_id=f"{i}.0"
                )

        source.stream = _many
        with _fake_slack_web_sdk(MagicMock(return_value=client)):
            task = asyncio.create_task(runner._stream_source("wf", source))
            await asyncio.sleep(0.1)
            held = read
            stuck.set()
            await asyncio.wait_for(task, timeout=2.0)

        assert held == 3
        assert queue_sink.submit.await_count == 20

    async def test_non_slack_source_never_calls_start_progress(self) -> None:
        """A plain MagicMock() source (github/jira/cron in these tests) must not
        spuriously satisfy the isinstance check via Mock's auto-attribute creation."""
        runner = WatchRunner(Path("/tmp/proj"))
        runner._running = True
        runner._active_triggers["wf"] = TriggerConfig()
        source = MagicMock()
        event = TriggerEvent(source_type="github", event_type="pr_opened", scope_id="owner/repo", thread_id="42")

        submitted = await self._run_and_capture(runner, source, event)

        assert len(submitted) == 1
        assert submitted[0].on_complete is None
        assert submitted[0].progress is None
        source.start_progress.assert_not_called()


# ---------------------------------------------------------------------------
# SlackBoltEventSource — poll fallback backoff
# ---------------------------------------------------------------------------


class TestSlackPollFallbackBackoff:
    """_poll_fallback applies exponential backoff; sleep = max(poll_interval, min(poll_interval * 2^n, 300))."""

    def _make_poll_source(self, *, channel_ids: list[str], poll_interval: float = 5.0) -> Any:
        from abt.watch.sources.slack import SlackBoltEventSource

        trigger = TriggerConfig(
            type="slack",
            config={
                "channel_ids": channel_ids,
                "events": ["message"],
                "poll_interval_seconds": poll_interval,
            },
        )
        source = SlackBoltEventSource(trigger, credentials={"bot_token": "xoxb-fake"})
        source._bot_token = "xoxb-fake"
        source._running = True
        return source

    async def test_backoff_increases_on_repeated_errors(self) -> None:
        """Error counter drives exponential sleep; first loop uses poll_interval."""
        source = self._make_poll_source(channel_ids=["C1"])

        call_count = 0

        def fail_then_stop(*_a, **_k):
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                source._running = False
            raise RuntimeError("api error")

        sleep_calls: list[float] = []

        with (
            _fake_slack_web_sdk(),
            patch(
                "abt.watch.sources.slack.asyncio.sleep",
                new_callable=AsyncMock,
                side_effect=lambda t: sleep_calls.append(t),
            ),
            patch("abt.watch.sources.slack.asyncio.get_running_loop") as mock_loop,
        ):
            loop = MagicMock()
            loop.run_in_executor = AsyncMock(side_effect=fail_then_stop)
            mock_loop.return_value = loop
            async for _ in source._poll_fallback():
                pass

        # Error occurs before sleep: 1 error → backoff = max(5, 5*2^1) = 10s.
        # 2 errors → max(5, 5*2^2) = 20s. Loop stops after call_count >= 3.
        assert sleep_calls[0] == 10.0
        assert sleep_calls[1] == 20.0

    async def test_backoff_floor_is_poll_interval(self) -> None:
        """When poll_interval > 300 backoff never drops below poll_interval."""
        source = self._make_poll_source(channel_ids=["C1"], poll_interval=600.0)

        def fail(*_a, **_k):
            raise RuntimeError("error")

        sleep_calls: list[float] = []

        async def fake_sleep(t: float) -> None:
            sleep_calls.append(t)
            source._running = False  # stop after first sleep

        with (
            _fake_slack_web_sdk(),
            patch("abt.watch.sources.slack.asyncio.sleep", side_effect=fake_sleep),
            patch("abt.watch.sources.slack.asyncio.get_running_loop") as mock_loop,
        ):
            loop = MagicMock()
            loop.run_in_executor = AsyncMock(side_effect=fail)
            mock_loop.return_value = loop
            async for _ in source._poll_fallback():
                pass

        assert len(sleep_calls) == 1
        assert sleep_calls[0] >= 600.0

    async def test_polled_message_without_channel_field_is_not_dropped(self) -> None:
        """conversations.history messages don't carry a "channel" field (it's
        implicit in the request) — the channel filter must not drop them."""
        source = self._make_poll_source(channel_ids=["C1"])

        async def fake_process_event(event: dict, *, event_type_hint: str) -> None:
            source._enqueue(
                TriggerEvent(
                    source_type="slack",
                    event_type=event_type_hint,
                    scope_id=event.get("channel"),
                    thread_id=event.get("ts"),
                    text=event.get("text", ""),
                    raw=event,
                )
            )

        call_count = 0

        def one_message_then_stop(*_a, **_k):
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                source._running = False
            return {"messages": [{"ts": "1.1", "text": "hi", "user": "U1"}]} if call_count == 1 else {"messages": []}

        with (
            _fake_slack_web_sdk(),
            patch("abt.watch.sources.slack.asyncio.sleep", new_callable=AsyncMock),
            patch("abt.watch.sources.slack.asyncio.get_running_loop") as mock_loop,
            patch.object(source, "_process_event", side_effect=fake_process_event),
        ):
            loop = MagicMock()
            loop.run_in_executor = AsyncMock(side_effect=one_message_then_stop)
            mock_loop.return_value = loop
            events = [event async for event in source._poll_fallback()]

        assert len(events) == 1
        assert events[0].scope_id == "C1"


# ---------------------------------------------------------------------------
# GitHubPollEventSource
# ---------------------------------------------------------------------------


def _make_github_source(
    *,
    repo: str = "owner/repo",
    events: list[str] | None = None,
    actions: list[str] | None = None,
    ignore_bots: bool = True,
    branches: list[str] | None = None,
    labels: list[str] | None = None,
    poll_interval: float = 5.0,
) -> Any:
    from abt.watch.sources.github import GitHubPollEventSource

    trigger = TriggerConfig(
        type="github",
        config={
            "repo": repo,
            "events": events or ["pull_request"],
            "actions": actions or [],
            "poll_interval_seconds": poll_interval,
        },
        filter={
            "ignore_bots": ignore_bots,
            "branches": branches or [],
            "labels": labels or [],
        },
    )
    src = GitHubPollEventSource(trigger, credentials={"token": "ghp_fake"})
    src._running = True
    return src


def _pr_event(
    event_id: str = "1",
    action: str = "opened",
    actor_type: str = "User",
    actor_login: str = "alice",
    head_ref: str = "feat/x",
    base_ref: str = "main",
    pr_number: int = 42,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": "PullRequestEvent",
        "created_at": "2026-01-01T00:00:00Z",
        "actor": {"login": actor_login, "type": actor_type},
        "payload": {
            "action": action,
            "pull_request": {
                "number": pr_number,
                "title": "Test PR",
                "head": {"ref": head_ref},
                "base": {"ref": base_ref},
                "labels": [{"name": lb} for lb in (labels or [])],
            },
        },
    }


class TestGitHubPollEventSourceWatermark:
    async def test_first_poll_seeds_watermark_and_returns_empty(self) -> None:
        import json

        src = _make_github_source()
        events = [_pr_event("10"), _pr_event("9")]

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {"etag": '"abc"'}, json.dumps(events).encode())
            result = await src._poll_events()

        assert result == []
        assert src._last_event_id == "10"
        assert src._etag == '"abc"'

    async def test_first_poll_empty_payload_sets_empty_string_watermark(self) -> None:
        src = _make_github_source()

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, b"[]")
            result = await src._poll_events()

        assert result == []
        assert src._last_event_id == ""

    async def test_second_poll_emits_new_events(self) -> None:
        import json

        src = _make_github_source()
        src._last_event_id = "9"

        new_events = [_pr_event("11"), _pr_event("10"), _pr_event("9")]

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps(new_events).encode())
            result = await src._poll_events()

        assert len(result) == 2
        assert src._last_event_id == "11"

    async def test_304_returns_empty_without_changing_watermark(self) -> None:
        src = _make_github_source()
        src._last_event_id = "5"
        src._etag = '"xyz"'

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (304, {}, b"")
            result = await src._poll_events()

        assert result == []
        assert src._last_event_id == "5"


class TestGitHubPollEventSourceFilters:
    async def test_bot_filtered_when_ignore_bots_true(self) -> None:
        import json

        src = _make_github_source(ignore_bots=True)
        src._last_event_id = "0"
        ev = _pr_event("1", actor_type="Bot")

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([ev]).encode())
            result = await src._poll_events()

        assert result == []

    async def test_bot_passes_when_ignore_bots_false(self) -> None:
        import json

        src = _make_github_source(ignore_bots=False)
        src._last_event_id = "0"
        ev = _pr_event("1", actor_type="Bot")

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([ev]).encode())
            result = await src._poll_events()

        assert len(result) == 1

    async def test_action_filter_excludes_non_matching(self) -> None:
        import json

        src = _make_github_source(actions=["opened"])
        src._last_event_id = "0"
        ev = _pr_event("1", action="closed")

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([ev]).encode())
            result = await src._poll_events()

        assert result == []

    async def test_branch_filter_excludes_off_branch(self) -> None:
        import json

        src = _make_github_source(branches=["main"])
        src._last_event_id = "0"
        ev = _pr_event("1", head_ref="feat/other", base_ref="develop")

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([ev]).encode())
            result = await src._poll_events()

        assert result == []

    async def test_label_filter_excludes_unlabelled(self) -> None:
        import json

        src = _make_github_source(labels=["urgent"])
        src._last_event_id = "0"
        ev = _pr_event("1", labels=["trivial"])

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([ev]).encode())
            result = await src._poll_events()

        assert result == []

    async def test_label_filter_passes_matching_label(self) -> None:
        import json

        src = _make_github_source(labels=["urgent"])
        src._last_event_id = "0"
        ev = _pr_event("1", labels=["urgent", "bug"])

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([ev]).encode())
            result = await src._poll_events()

        assert len(result) == 1


class TestGitHubPollEventSourceStreamBehavior:
    async def test_cancelled_error_propagates_through_stream(self) -> None:
        src = _make_github_source()
        src._last_event_id = "0"

        async def raise_cancelled(*_a, **_kw):
            raise asyncio.CancelledError

        with patch.object(src, "_poll_events", side_effect=raise_cancelled):
            with pytest.raises(asyncio.CancelledError):
                async for _ in src.stream():
                    pass

    async def test_stop_sets_running_false(self) -> None:
        src = _make_github_source()
        assert src._running is True
        await src.stop()
        assert src._running is False

    async def test_start_rejects_malformed_repo(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        trigger = TriggerConfig(
            type="github",
            config={"repo": "not-valid", "events": ["pull_request"]},
            filter={},
        )
        src = GitHubPollEventSource(trigger, credentials={"token": "ghp_fake"})

        with (
            patch("abt.watch.sources.github.GitHubPollEventSource._resolve_token", return_value="ghp_fake"),
            pytest.raises((ValueError, RuntimeError)),
        ):
            await src.start()

    async def test_start_rejects_empty_repo(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        trigger = TriggerConfig(type="github", config={"repo": ""}, filter={})
        src = GitHubPollEventSource(trigger, credentials={"token": "ghp_fake"})
        with pytest.raises(ValueError, match="config.repo"):
            await src.start()

    async def test_start_rejects_missing_token(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        trigger = TriggerConfig(type="github", config={"repo": "owner/repo"}, filter={})
        src = GitHubPollEventSource(trigger, credentials={})
        with (
            patch("abt.adapters.github.client._github_owner_repo_segments", return_value=("owner", "repo")),
            patch("abt.adapters.github.client.get_github_token", return_value=None),
            pytest.raises(ValueError, match="GITHUB_TOKEN"),
        ):
            await src.start()

    async def test_stream_recovers_from_transient_error(self) -> None:
        src = _make_github_source()
        src._last_event_id = "0"

        call_count = 0

        async def fail_then_stop():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("transient")
            src._running = False
            return []

        with (
            patch.object(src, "_poll_events", side_effect=fail_then_stop),
            patch("abt.watch.sources.github.asyncio.sleep", new_callable=AsyncMock),
        ):
            collected = []
            async for ev in src.stream():
                collected.append(ev)

        assert call_count == 2


class TestGitHubPollEventSourceEdgeCases:
    async def test_poll_raises_on_invalid_json(self) -> None:
        src = _make_github_source()
        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, b"not json{")
            with pytest.raises(RuntimeError, match="invalid JSON"):
                await src._poll_events()

    async def test_poll_returns_empty_on_non_list_payload(self) -> None:
        import json

        src = _make_github_source()
        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps({"not": "a list"}).encode())
            result = await src._poll_events()
        assert result == []

    async def test_branch_filter_push_event_ref_match(self) -> None:
        import json

        src = _make_github_source(events=["push"], actions=[], branches=["main"])
        src._last_event_id = "0"

        push_event = {
            "id": "1",
            "type": "PushEvent",
            "created_at": "2026-01-01T00:00:00Z",
            "actor": {"login": "bob", "type": "User"},
            "payload": {"action": "", "ref": "refs/heads/main"},
        }

        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([push_event]).encode())
            await src._poll_events()  # seed watermark

        push_event2 = dict(push_event, id="2")
        with patch("abt.watch.sources.github.GitHubPollEventSource._do_request") as mock_req:
            mock_req.return_value = (200, {}, json.dumps([push_event2, push_event]).encode())
            result = await src._poll_events()

        assert len(result) == 1
        assert result[0].event_type == "push"
        assert result[0].thread_id == "refs/heads/main"

    def test_extract_thread_id_returns_ref_for_push(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        result = GitHubPollEventSource._extract_thread_id({"ref": "refs/heads/feat/x"})
        assert result == "refs/heads/feat/x"

    def test_extract_text_issue_comment(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        result = GitHubPollEventSource._extract_text("issue_comment", {"comment": {"body": "hello"}})
        assert result == "hello"

    def test_extract_text_no_pr_returns_none(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        result = GitHubPollEventSource._extract_text("push", {})
        assert result is None

    def test_parse_timestamp_missing_created_at(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        ts = GitHubPollEventSource._parse_timestamp({})
        assert ts > 0

    def test_parse_timestamp_invalid_format(self) -> None:
        from abt.watch.sources.github import GitHubPollEventSource

        ts = GitHubPollEventSource._parse_timestamp({"created_at": "not-a-date"})
        assert ts > 0

    async def test_do_request_304_http_error(self) -> None:
        from urllib.error import HTTPError
        from urllib.request import Request

        from abt.watch.sources.github import GitHubPollEventSource

        req = Request("https://api.github.com/repos/owner/repo/events", method="GET")

        def raise_304(req, timeout=None):
            raise HTTPError(req.full_url, 304, "Not Modified", {}, None)

        with patch("abt.watch.sources.github.urlopen_same_origin_headers", side_effect=raise_304):
            status, _headers, body = GitHubPollEventSource._do_request(req)

        assert status == 304
        assert body == b""


class TestEnsureWatchLogging:
    """SDK entrypoints must get console logging; the CLI / embedders keep theirs."""

    @pytest.fixture(autouse=True)
    def _restore_logging(self):
        """Save/restore handlers+level for every logger these tests touch."""
        names = [None, "abt", "abt.watch"]  # None == root
        saved = [(logging.getLogger(n), logging.getLogger(n).handlers[:], logging.getLogger(n).level) for n in names]
        yield
        for lg, handlers, level in saved:
            lg.handlers[:] = handlers
            lg.setLevel(level)

    @staticmethod
    def _clear_watch_chain() -> None:
        for n in (None, "abt", "abt.watch"):
            logging.getLogger(n).handlers.clear()

    def test_configures_when_app_left_it_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Bare SDK launch (nothing configured) -> a console handler is installed at INFO."""
        from abt.watch.runner import ensure_watch_logging

        monkeypatch.delenv("ABT_LOG_LEVEL", raising=False)  # deterministic: don't inherit CI's level
        self._clear_watch_chain()
        ensure_watch_logging()
        assert logging.getLogger().handlers, "watch service would log nothing"
        assert any(h.level <= logging.INFO for h in logging.getLogger().handlers)

    def test_noop_when_root_already_configured(self) -> None:
        """An app's root handler must not be clobbered (library-logging etiquette)."""
        from abt.watch.runner import ensure_watch_logging

        self._clear_watch_chain()
        root = logging.getLogger()
        sentinel = logging.StreamHandler()
        root.addHandler(sentinel)
        ensure_watch_logging()
        assert root.handlers == [sentinel]

    def test_noop_when_only_abt_logger_configured(self) -> None:
        """Regression: a handler on 'abt' (root unset) must NOT trigger a second root handler."""
        from abt.watch.runner import ensure_watch_logging

        self._clear_watch_chain()
        logging.getLogger("abt").addHandler(logging.NullHandler())
        ensure_watch_logging()
        # No duplicate: nothing added to root (watch records already reach the 'abt' handler).
        assert logging.getLogger().handlers == []

    def test_installs_the_console_when_only_the_service_log_capture_is_attached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: the service owns ``abt.log`` (a file handler on ``abt``) before it sets up logging.

        That file handler is not a console. Counting it as "the app configured logging" left a service
        started through the SDK with no console logging at all: no startup line, no per-dispatch INFO.
        """
        from abt.infra.cli_logging import service_file_log_capture
        from abt.watch.runner import ensure_watch_logging

        monkeypatch.delenv("ABT_LOG_LEVEL", raising=False)
        self._clear_watch_chain()
        with service_file_log_capture(tmp_path):
            ensure_watch_logging()

        consoles = [h for h in logging.getLogger().handlers if not isinstance(h, logging.FileHandler)]
        assert consoles
        assert min(h.level for h in consoles) <= logging.INFO

    def test_a_host_handler_next_to_the_log_capture_still_wins(self, tmp_path: Path) -> None:
        """Only abt's own capture is ignored: an embedder's handler on ``abt`` keeps meaning "already configured"."""
        from abt.infra.cli_logging import service_file_log_capture
        from abt.watch.runner import ensure_watch_logging

        self._clear_watch_chain()
        with service_file_log_capture(tmp_path):
            logging.getLogger("abt").addHandler(logging.NullHandler())
            ensure_watch_logging()

        assert logging.getLogger().handlers == []

    def test_a_non_propagating_logger_is_judged_by_its_own_handlers(self, tmp_path: Path) -> None:
        """A handler above a logger that does not propagate cannot receive that logger's records."""
        from abt.infra.cli_logging import logging_handler_reachable

        self._clear_watch_chain()
        logging.getLogger().addHandler(logging.NullHandler())
        watch = logging.getLogger("abt.watch")
        watch.propagate = False
        try:
            assert logging_handler_reachable("abt.watch") is False
        finally:
            watch.propagate = True

    def test_honors_abt_log_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ABT_LOG_LEVEL overrides the INFO default on the SDK path."""
        from abt.watch.runner import ensure_watch_logging

        monkeypatch.setenv("ABT_LOG_LEVEL", "WARNING")
        self._clear_watch_chain()
        ensure_watch_logging()
        assert any(h.level == logging.WARNING for h in logging.getLogger().handlers)


class TestProfileSelectionCredentials:
    """ProfileSelection.credentials: one namespace resolver for the trigger plane and the worker."""

    def _profile(self, creds: dict[str, str]) -> MagicMock:
        profile = MagicMock()
        profile.get_credentials.return_value = creds
        return profile

    def test_no_namespace_resolves_nothing_without_loading(self) -> None:
        from abt.watch.runner import ProfileSelection

        with patch.object(ProfileSelection, "load") as load:
            assert ProfileSelection().credentials(Path("/tmp/proj"), None) == {}

        load.assert_not_called()

    def test_prefers_the_active_profile(self) -> None:
        from abt.watch.runner import ProfileSelection

        profile = self._profile({"bot_token": "xoxb-active"})
        with (
            patch("abt.profiles._context.active_profile_or_none", return_value=profile),
            patch.object(ProfileSelection, "load") as load,
        ):
            creds = ProfileSelection().credentials(Path("/tmp/proj"), "slack")

        assert creds == {"bot_token": "xoxb-active"}
        profile.get_credentials.assert_called_once_with("slack")
        load.assert_not_called()

    def test_falls_back_to_the_profile_on_disk(self) -> None:
        from abt.watch.runner import ProfileSelection

        profile = self._profile({"bot_token": "xoxb-disk"})
        with (
            patch("abt.profiles._context.active_profile_or_none", return_value=None),
            patch.object(ProfileSelection, "load", return_value=profile) as load,
        ):
            creds = ProfileSelection().credentials(Path("/tmp/proj"), "slack")

        assert creds == {"bot_token": "xoxb-disk"}
        load.assert_called_once_with(Path("/tmp/proj"), publish_env=False)

    @pytest.mark.parametrize("error", [FileNotFoundError("profiles.yaml"), RuntimeError("bad yaml")])
    def test_an_unloadable_profile_fails_open_to_empty(self, error: Exception) -> None:
        from abt.watch.runner import ProfileSelection

        with (
            patch("abt.profiles._context.active_profile_or_none", return_value=None),
            patch.object(ProfileSelection, "load", side_effect=error),
        ):
            assert ProfileSelection().credentials(Path("/tmp/proj"), "slack") == {}


class TestLocalExecutorSteering:
    """A chat message for a thread whose run is in flight is handed to that run, not queued behind it."""

    THREAD = "slack:C1:100.0"

    @staticmethod
    def _slack_request(
        event_type: str, text: str, ts: str, *, thread: str = "100.0", raw: dict[str, Any] | None = None
    ) -> DispatchRequest:
        event = TriggerEvent(
            source_type="slack",
            event_type=event_type,
            scope_id="C1",
            thread_id=thread,
            text=text,
            event_id=ts,
            raw=raw or {},
        )
        return _request_from_event(event, trigger_config=TriggerConfig(vars={"message": "{{ event.text }}"}))

    async def test_a_reply_during_a_run_is_delivered_to_it(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        delivered: list[str] = []
        runs: list[dict[str, str]] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_)
            with steering_scope(self.THREAD) as channel:
                assert channel is not None
                opened.set()
                await release.wait()
                delivered.extend(m.text for m in channel.drain(self.THREAD))
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "why did signups drop?", "100.0"))
            await opened.wait()
            await executor.submit(self._slack_request("thread_reply", "found it myself", "101.0"))
            release.set()
            await executor.drain()

        assert delivered == ["found it myself"]
        assert runs == [{"message": "why did signups drop?"}]

    async def test_a_reply_the_run_never_read_runs_as_its_own_turn(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        runs: list[dict[str, str]] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_)
            if len(runs) > 1:
                return False
            with steering_scope(self.THREAD):
                opened.set()
                await release.wait()
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            await executor.submit(self._slack_request("thread_reply", "second", "101.0"))
            release.set()
            await executor.drain()

        assert runs == [{"message": "first"}, {"message": "second"}]

    async def test_events_that_are_not_chat_messages_still_wait_their_turn(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        runs: list[str] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_.get("message", ""))
            if len(runs) == 1:
                with steering_scope(self.THREAD) as channel:
                    opened.set()
                    await release.wait()
                    assert channel is not None and not channel.has_pending(self.THREAD)
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            await executor.submit(self._slack_request("reaction_added", "eyes", "101.0"))
            release.set()
            await executor.drain()

        assert runs == ["first", "eyes"]

    async def test_a_reply_in_another_thread_is_not_delivered_to_the_run(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        runs: list[str] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_["message"])
            if len(runs) == 1:
                with steering_scope(self.THREAD) as channel:
                    opened.set()
                    await release.wait()
                    assert channel is not None and not channel.has_pending(self.THREAD)
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            await executor.submit(self._slack_request("app_mention", "elsewhere", "200.0", thread="200.0"))
            release.set()
            await executor.drain()

        assert sorted(runs) == ["elsewhere", "first"]

    async def test_a_reply_reaches_the_run_while_every_slot_is_busy(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        delivered: list[str] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            with steering_scope(self.THREAD) as channel:
                assert channel is not None
                opened.set()
                await release.wait()
                delivered.extend(m.text for m in channel.drain(self.THREAD))
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            assert executor.available_slots == 0
            # Returns at once: it waits for no slot, so the run is still in flight when the message lands.
            await asyncio.wait_for(executor.submit(self._slack_request("thread_reply", "now", "101.0")), timeout=1)
            assert executor.available_slots == 0
            release.set()
            await executor.drain()

        assert delivered == ["now"]
        assert executor.available_slots == 1

    async def test_a_reply_with_attachments_runs_as_its_own_turn(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        runs: list[str] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_["message"])
            if len(runs) == 1:
                with steering_scope(self.THREAD) as channel:
                    opened.set()
                    await release.wait()
                    assert channel is not None and not channel.has_pending(self.THREAD)
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            await executor.submit(
                self._slack_request("thread_reply", "see image", "101.0", raw={"files": [{"id": "F1"}]})
            )
            release.set()
            await executor.drain()

        assert runs == ["first", "see image"]

    async def test_a_steered_reply_is_settled_once_the_run_has_read_it(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        opened, release, read = asyncio.Event(), asyncio.Event(), asyncio.Event()
        completed: list[str] = []

        async def on_complete() -> None:
            completed.append("reply settled")

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            with steering_scope(self.THREAD) as channel:
                assert channel is not None
                opened.set()
                await release.wait()
                channel.drain(self.THREAD)
                read.set()
            return False

        reply = dataclasses.replace(self._slack_request("thread_reply", "now", "101.0"), on_complete=on_complete)
        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            await executor.submit(reply)
            await asyncio.sleep(0.05)
            # The progress indicator of the reply stays up while the agent has not read it.
            assert completed == []
            release.set()
            await executor.drain()

        assert completed == ["reply settled"]

    @staticmethod
    def _acks_late_queue() -> MagicMock:
        queue = MagicMock()
        queue.acks_late = True
        queue.is_completed = AsyncMock(return_value=False)
        queue.mark_completed = AsyncMock()
        queue.ack = AsyncMock()
        return queue

    def _first_and_reply(self) -> tuple[DispatchRequest, DispatchRequest]:
        first = dataclasses.replace(
            self._slack_request("app_mention", "first", "100.0"), dedup_key="k1", entry_id="1-0"
        )
        reply = dataclasses.replace(
            self._slack_request("thread_reply", "second", "101.0"), dedup_key="k2", entry_id="2-0"
        )
        return first, reply

    async def test_a_failed_follow_up_leaves_its_entry_unacked_for_redelivery(self) -> None:
        from abt.contracts.steering import steering_scope

        queue = self._acks_late_queue()
        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1, queue=queue)
        opened, release = asyncio.Event(), asyncio.Event()

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            if vars_["message"] == "second":
                raise RuntimeError("follow-up failed")
            with steering_scope(self.THREAD):
                opened.set()
                await release.wait()
            return False

        first, reply = self._first_and_reply()
        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(first)
            await opened.wait()
            await executor.submit(reply)
            release.set()
            await executor.drain()

        queue.ack.assert_awaited_once_with("1-0")
        queue.mark_completed.assert_awaited_once_with("k1")

    async def test_a_follow_up_is_acked_once_it_has_run(self) -> None:
        from abt.contracts.steering import steering_scope

        queue = self._acks_late_queue()
        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1, queue=queue)
        opened, release = asyncio.Event(), asyncio.Event()
        acked_before_follow_up_ran: list[bool] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            if vars_["message"] == "second":
                acked_before_follow_up_ran.append(("2-0",) in [c.args for c in queue.ack.await_args_list])
                return False
            with steering_scope(self.THREAD):
                opened.set()
                await release.wait()
            return False

        first, reply = self._first_and_reply()
        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(first)
            await opened.wait()
            await executor.submit(reply)
            release.set()
            await executor.drain()

        assert acked_before_follow_up_ran == [False]
        queue.ack.assert_any_await("2-0")
        queue.mark_completed.assert_any_await("k2")

    async def test_a_follow_up_waits_for_a_free_slot(self) -> None:
        from abt.contracts.steering import steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, retry_attempts=1)
        opened, release = asyncio.Event(), asyncio.Event()
        running = peak = 0
        runs: list[str] = []

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            nonlocal running, peak
            runs.append(vars_["message"])
            if vars_["message"] == "first":
                with steering_scope(self.THREAD):
                    opened.set()
                    await release.wait()
                return False
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            await opened.wait()
            await executor.submit(self._slack_request("thread_reply", "second", "101.0"))
            other = asyncio.create_task(
                executor.submit(self._slack_request("app_mention", "other", "200.0", thread="200.0"))
            )
            await asyncio.sleep(0)
            release.set()
            await other
            await executor.drain()

        assert sorted(runs) == ["first", "other", "second"]
        assert peak == 1
        assert executor.available_slots == 1

    async def test_a_run_ending_on_another_thread_still_dispatches_the_unread_reply(self) -> None:
        import threading

        from abt.contracts.steering import is_steerable, steering_scope

        executor = LocalExecutor(Path("/tmp"), max_concurrent=2, retry_attempts=1)
        release = threading.Event()
        runs: list[str] = []

        def in_worker_thread() -> None:
            with steering_scope(self.THREAD):
                release.wait(5)

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_["message"])
            if len(runs) == 1:
                await asyncio.to_thread(in_worker_thread)
            return False

        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(self._slack_request("app_mention", "first", "100.0"))
            while not is_steerable(self.THREAD):
                await asyncio.sleep(0.01)
            await executor.submit(self._slack_request("thread_reply", "second", "101.0"))
            release.set()
            await asyncio.wait_for(executor.drain(), timeout=2)

        assert runs == ["first", "second"]
