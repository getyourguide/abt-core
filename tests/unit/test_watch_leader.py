"""Unit tests for leader election (`abt watch produce` replica safety).

Slack Socket Mode drops events silently when 2+ replicas each open a socket
sharing one app token, so replicas: N is only safe if exactly one is active
at a time. LeaderElectedRunner enforces that via a Redis lease; these tests
drive its state machine directly (via `_tick()`) rather than through real
wall-clock waits, since the production loop's cadence is derived from
`lease_seconds` and asserting on real timing would be slow and flaky.
"""

from __future__ import annotations

import asyncio
import contextlib

from abt.watch.leader import LeaderElectedRunner, default_group


class _FakeLeaseQueue:
    """Mimics RedisQueue's lease methods (see test_watch_queue.py::TestLease
    for the real Redis-backed semantics these mirror)."""

    def __init__(self) -> None:
        self.holder: str | None = None
        self.acquire_calls = 0
        self.renew_calls = 0
        self.release_calls = 0
        self.acquire_result = True
        self.renew_result = True
        self.raise_on_renew = False
        self.raise_on_acquire = False

    async def acquire_lease(self, group: str, holder_id: str, lease_seconds: float) -> bool:
        self.acquire_calls += 1
        if self.raise_on_acquire:
            raise RuntimeError("redis down")
        if self.acquire_result:
            self.holder = holder_id
        return self.acquire_result

    async def renew_lease(self, group: str, holder_id: str, lease_seconds: float) -> bool:
        self.renew_calls += 1
        if self.raise_on_renew:
            raise RuntimeError("redis down")
        return self.renew_result

    async def release_lease(self, group: str, holder_id: str) -> None:
        self.release_calls += 1
        if self.holder == holder_id:
            self.holder = None


class _FakeInnerRunner:
    """Mimics WatchRunner's run()/stop() contract: blocks until stopped."""

    def __init__(self) -> None:
        self.stopped = False
        self.run_started = asyncio.Event()
        self._stop_event = asyncio.Event()

    async def run(self) -> None:
        self.run_started.set()
        await self._stop_event.wait()

    async def stop(self) -> None:
        self.stopped = True
        self._stop_event.set()


class _CrashingInner:
    """An inner runner whose run() always raises immediately — for crash-path tests."""

    async def run(self) -> None:
        raise RuntimeError("boom")

    async def stop(self) -> None:
        pass


def _make_runner(queue: _FakeLeaseQueue, **kwargs) -> tuple[LeaderElectedRunner, list[_FakeInnerRunner]]:
    created: list[_FakeInnerRunner] = []

    def factory() -> _FakeInnerRunner:
        inner = _FakeInnerRunner()
        created.append(inner)
        return inner

    runner = LeaderElectedRunner(
        factory, queue, group="g1", holder_id="holder-a", lease_seconds=kwargs.pop("lease_seconds", 10.0), **kwargs
    )
    return runner, created


class TestDefaultGroup:
    def test_watch_all_is_a_shared_group(self) -> None:
        assert default_group(selectors=None, tags=None, watch_all=True) == "all"

    def test_selectors_join_sorted(self) -> None:
        assert default_group(selectors=["wf2", "wf1"], tags=None, watch_all=False) == "wf1,wf2"

    def test_tags_included_and_prefixed(self) -> None:
        assert default_group(selectors=None, tags=["team:infra"], watch_all=False) == "tag:team:infra"

    def test_empty_selection_falls_back_to_all(self) -> None:
        assert default_group(selectors=None, tags=None, watch_all=False) == "all"

    def test_different_selections_produce_different_groups(self) -> None:
        a = default_group(selectors=["wf1"], tags=None, watch_all=False)
        b = default_group(selectors=["wf2"], tags=None, watch_all=False)
        assert a != b


class TestLeaderElectedRunnerTick:
    async def test_acquires_leadership_when_lease_is_free(self) -> None:
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue)

        await runner._tick()
        await asyncio.sleep(0)  # let the inner run() task actually start

        assert runner._is_leader is True
        assert len(created) == 1
        await asyncio.wait_for(created[0].run_started.wait(), timeout=1.0)

    async def test_stays_standby_when_lease_held_by_other(self) -> None:
        queue = _FakeLeaseQueue()
        queue.acquire_result = False
        runner, created = _make_runner(queue)

        await runner._tick()

        assert runner._is_leader is False
        assert created == []
        assert queue.acquire_calls == 1

    async def test_does_not_reacquire_once_already_leader(self) -> None:
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue)

        await runner._tick()
        await runner._tick()  # should renew, not acquire again

        assert queue.acquire_calls == 1
        assert queue.renew_calls == 1
        assert len(created) == 1  # factory only called once

    async def test_renew_success_keeps_leadership(self) -> None:
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue)
        await runner._tick()
        await asyncio.sleep(0)

        await runner._tick()

        assert runner._is_leader is True
        assert created[0].stopped is False

    async def test_renew_explicit_false_steps_down_immediately(self) -> None:
        """Redis affirmatively says another holder owns it now — step down right
        away, don't wait for our own local deadline."""
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue)
        await runner._tick()
        await asyncio.sleep(0)

        queue.renew_result = False
        # Deadline hasn't passed yet, but renew_lease() returning False is Redis
        # actively telling us we lost it — the local-deadline fallback below is
        # only for the "can't confirm at all" (exception) case.
        runner._lease_deadline = float("inf")
        await runner._tick()

        assert runner._is_leader is False
        assert created[0].stopped is True
        # _step_down() always attempts release_lease() as best-effort cleanup;
        # against real Redis this is a harmless no-op when we no longer hold it
        # (see TestLease::test_release_is_noop_for_wrong_holder).
        assert queue.release_calls == 1

    async def test_split_brain_guard_keeps_leadership_before_local_deadline_on_redis_outage(self) -> None:
        """Renew raises (Redis unreachable) but our own lease deadline hasn't
        passed yet — must NOT step down prematurely on a transient blip."""
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue, lease_seconds=10.0)
        await runner._tick()
        await asyncio.sleep(0)

        queue.raise_on_renew = True
        await runner._tick()  # renew raises, but deadline (set 10s out) hasn't passed

        assert runner._is_leader is True
        assert created[0].stopped is False

    async def test_split_brain_guard_steps_down_after_local_deadline_on_sustained_outage(self) -> None:
        """Renew keeps raising and our own lease deadline DOES pass — step down
        rather than assume we're still safely leader with no way to confirm it."""
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue, lease_seconds=10.0)
        await runner._tick()
        await asyncio.sleep(0)

        queue.raise_on_renew = True
        runner._lease_deadline = 0.0  # force "already past deadline"
        await runner._tick()

        assert runner._is_leader is False
        assert created[0].stopped is True

    async def test_acquire_exception_is_swallowed_stays_standby(self) -> None:
        queue = _FakeLeaseQueue()
        queue.raise_on_acquire = True
        runner, created = _make_runner(queue)

        await runner._tick()  # must not raise

        assert runner._is_leader is False
        assert created == []


class TestLeaderElectedRunnerLifecycle:
    async def test_stop_releases_lease_and_stops_inner(self) -> None:
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue)
        await runner._tick()
        await asyncio.sleep(0)

        await runner._step_down()

        assert created[0].stopped is True
        assert runner._is_leader is False
        assert queue.release_calls == 1
        assert queue.holder is None

    async def test_factory_failure_releases_the_just_won_lease(self) -> None:
        """Regression: acquiring the lease (SET NX PX) succeeds before the factory
        even runs — if constructing/starting the inner runner then raises, the
        lease must not be left dangling with is_leader stuck True (which would
        renew forever for a leader that never actually started anything)."""
        queue = _FakeLeaseQueue()

        def broken_factory():
            raise RuntimeError("bad config")

        runner = LeaderElectedRunner(broken_factory, queue, group="g1", holder_id="holder-a", lease_seconds=10.0)
        runner._running = True

        await runner._tick()
        for bg in list(runner._background_tasks):
            await bg

        assert runner._is_leader is False
        assert runner._inner_task is None
        assert queue.release_calls == 1
        assert queue.holder is None
        # Regression: without this, health_status() reported 200 even though
        # nothing was actually running.
        assert runner._last_error is not None
        assert runner._last_error == "RuntimeError"
        code, _payload = runner.health_status()
        assert code == 503

    async def test_step_down_when_never_leader_is_noop(self) -> None:
        queue = _FakeLeaseQueue()
        runner, _created = _make_runner(queue)

        await runner._step_down()  # must not raise

        assert queue.release_calls == 0

    async def test_run_and_stop_full_cycle(self) -> None:
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue, lease_seconds=100.0)  # long enough no tick fires during the test

        run_task = asyncio.create_task(runner.run())
        # Wait for the first tick (fires immediately on loop entry) to acquire.
        for _ in range(100):
            if runner._is_leader:
                break
            await asyncio.sleep(0.01)
        assert runner._is_leader is True

        await runner.stop()
        await asyncio.wait_for(run_task, timeout=2.0)

        assert created[0].stopped is True
        assert queue.release_calls == 1

    async def test_run_awaits_background_release_tasks_before_returning(self) -> None:
        """Regression: a crash schedules a background lease-release task; run()
        must await it before returning, or the CLI can close the event loop
        while it's still in flight (dropped release / 'Task was destroyed but
        it is pending' warnings)."""
        queue = _FakeLeaseQueue()
        release_gate = asyncio.Event()

        async def slow_release(group: str, holder_id: str) -> None:
            await release_gate.wait()
            queue.release_calls += 1
            if queue.holder == holder_id:
                queue.holder = None

        queue.release_lease = slow_release  # type: ignore[method-assign]

        runner = LeaderElectedRunner(_CrashingInner, queue, group="g1", holder_id="holder-a", lease_seconds=100.0)

        run_task = asyncio.create_task(runner.run())
        for _ in range(100):
            if runner._background_tasks:
                break
            await asyncio.sleep(0.01)
        assert runner._background_tasks  # the crash scheduled a release

        await runner.stop()
        await asyncio.sleep(0.05)
        assert not run_task.done()  # blocked on the still-gated release

        release_gate.set()
        await asyncio.wait_for(run_task, timeout=2.0)
        assert queue.release_calls == 1

    async def test_inner_crash_clears_leader_state(self) -> None:
        queue = _FakeLeaseQueue()
        runner = LeaderElectedRunner(_CrashingInner, queue, group="g1", holder_id="holder-a", lease_seconds=10.0)
        await runner._tick()
        task = runner._inner_task
        assert task is not None
        with contextlib.suppress(RuntimeError):
            await task  # let the crashing task run to completion...
        await asyncio.sleep(0)  # ...then let its done-callback (call_soon) fire

        assert runner._is_leader is False
        assert runner._last_error is not None
        assert runner._last_error == "RuntimeError"

    async def test_inner_crash_releases_lease_for_immediate_reacquisition(self) -> None:
        """Regression: after a crash the lease must be released, so even the SAME holder can reacquire
        at once; an unreleased lease would block it for a full lease_seconds with nothing running."""
        queue = _FakeLeaseQueue()

        runner = LeaderElectedRunner(_CrashingInner, queue, group="g1", holder_id="holder-a", lease_seconds=10.0)
        await runner._tick()
        task = runner._inner_task
        assert task is not None
        with contextlib.suppress(RuntimeError):
            await task
        await asyncio.sleep(0)  # let the done-callback schedule the background release
        for bg in list(runner._background_tasks):
            await bg  # let the background release itself complete

        assert queue.release_calls == 1
        assert queue.holder is None

        await runner._tick()  # immediately reacquirable — no need to wait out lease_seconds
        assert runner._is_leader is True

    async def test_last_error_cleared_after_successful_reacquisition(self) -> None:
        """Regression: last_error must clear after a successful reacquisition, or health_status() stays 503
        forever and a k8s liveness probe restarts a healthy pod indefinitely."""
        queue = _FakeLeaseQueue()

        runner = LeaderElectedRunner(_CrashingInner, queue, group="g1", holder_id="holder-a", lease_seconds=10.0)
        runner._running = True
        await runner._tick()
        task = runner._inner_task
        assert task is not None
        with contextlib.suppress(RuntimeError):
            await task
        await asyncio.sleep(0)
        for bg in list(runner._background_tasks):
            await bg
        assert runner._last_error is not None  # sanity: the crash did latch an error

        await runner._tick()  # reacquire

        assert runner._last_error is None
        code, _payload = runner.health_status()
        assert code == 200


class TestLeaderElectedRunnerHealth:
    def test_standby_is_healthy(self) -> None:
        queue = _FakeLeaseQueue()
        runner, _created = _make_runner(queue)
        runner._running = True

        code, payload = runner.health_status()

        assert code == 200
        assert payload["healthy"] is True
        assert payload["leader"] is False

    async def test_leader_is_healthy_and_reports_inner_status(self) -> None:
        queue = _FakeLeaseQueue()
        runner, created = _make_runner(queue)
        runner._running = True
        await runner._tick()
        await asyncio.sleep(0)
        created[0].health_status = lambda: (200, {"inner_field": "yes"})  # type: ignore[attr-defined]

        code, payload = runner.health_status()

        assert code == 200
        assert payload["leader"] is True
        assert payload["inner"] == {"inner_field": "yes"}

    def test_unhealthy_when_not_running(self) -> None:
        queue = _FakeLeaseQueue()
        runner, _created = _make_runner(queue)
        runner._running = False

        code, payload = runner.health_status()

        assert code == 503
        assert payload["healthy"] is False

    def test_unhealthy_on_last_error(self) -> None:
        queue = _FakeLeaseQueue()
        runner, _created = _make_runner(queue)
        runner._running = True
        runner._last_error = "boom"

        code, payload = runner.health_status()

        assert code == 503
        assert payload["last_error"] == "boom"
