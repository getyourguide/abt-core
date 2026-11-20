"""Unit tests for the Redis Streams queue (`abt watch produce` -> `abt watch consume` transport)."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from typing import Any
from unittest.mock import AsyncMock, patch

import orjson
import pytest

from abt.watch.queue import (
    _BLOCK_MS,
    _SOCKET_TIMEOUT_SECONDS,
    MAX_CONSECUTIVE_QUEUE_FAILURES,
    QueuePublisherSink,
    RedisDeduper,
    RedisQueue,
)


@pytest.fixture(autouse=True)
def _no_publish_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.watch.queue._PUBLISH_RETRY_DELAY_SECONDS", 0)


@pytest.fixture
async def queue():
    """A RedisQueue backed by fakeredis instead of a real server."""
    import fakeredis.aioredis as fakeredis_aioredis

    fake_client = fakeredis_aioredis.FakeRedis(decode_responses=True)
    with patch("redis.asyncio.from_url", return_value=fake_client):
        q = RedisQueue("redis://localhost:6379", consumer_name="worker-1")
    yield q
    await q.close()


class TestConsumerNameDefault:
    """No --worker-id required: the default must be unique in every deployment
    topology (k8s pods, docker-compose replicas, and bare multi-process hosts)
    without an operator ever setting it."""

    def test_defaults_to_hostname_and_pid(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            q = RedisQueue("redis://localhost:6379")
        assert q._consumer_name == f"{socket.gethostname()}-{os.getpid()}"

    def test_explicit_consumer_name_overrides_default(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            q = RedisQueue("redis://localhost:6379", consumer_name="my-explicit-id")
        assert q._consumer_name == "my-explicit-id"

    def test_two_processes_on_same_host_get_distinct_names(self) -> None:
        """The bare-multi-process-on-one-host case bare hostname alone would collide on."""
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            q1 = RedisQueue("redis://localhost:6379")
            with patch("os.getpid", return_value=os.getpid() + 1):
                q2 = RedisQueue("redis://localhost:6379")
        assert q1._consumer_name != q2._consumer_name


class TestSocketTimeout:
    """redis-py's own default socket_timeout (5s) is tighter than a BLOCK-ing
    XREADGROUP (3s) plus real network/TLS jitter to a managed Redis — the client
    then raises its own spurious TimeoutError while the server is still
    legitimately holding the read open. Only the dedicated consume connection
    widens past _BLOCK_MS; the control connection (ping/publish/dedup/leases/
    hygiene) must keep redis-py's fast default so a dead Redis still fails fast."""

    def test_consume_client_gets_the_widened_timeout(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        control_client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        consume_client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        with patch("redis.asyncio.from_url", side_effect=[control_client, consume_client]) as mock_from_url:
            q = RedisQueue("redis://localhost:6379")

        # Two distinct connections, not the same client passed twice — a
        # static return_value in this test would pass even if __init__
        # regressed to sharing one connection for both roles.
        assert q._client is control_client
        assert q._consume_client is consume_client
        assert q._client is not q._consume_client

        assert mock_from_url.call_count == 2
        control_kwargs = mock_from_url.call_args_list[0].kwargs
        consume_kwargs = mock_from_url.call_args_list[1].kwargs

        assert "socket_timeout" not in control_kwargs

        socket_timeout = consume_kwargs["socket_timeout"]
        assert socket_timeout == _SOCKET_TIMEOUT_SECONDS
        # Regression guard on the margin itself, not just "some value was passed":
        # a value that crept back down near _BLOCK_MS would reintroduce the
        # spurious-timeout bug while still passing a looser ">" check.
        assert socket_timeout - _BLOCK_MS / 1000 >= 10.0

    async def test_close_closes_both_connections(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        control_client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        consume_client = fakeredis_aioredis.FakeRedis(decode_responses=True)
        with patch("redis.asyncio.from_url", side_effect=[control_client, consume_client]):
            q = RedisQueue("redis://localhost:6379")

        with (
            patch.object(control_client, "aclose", AsyncMock(wraps=control_client.aclose)) as control_close,
            patch.object(consume_client, "aclose", AsyncMock(wraps=consume_client.aclose)) as consume_close,
        ):
            await q.close()

        control_close.assert_awaited_once()
        consume_close.assert_awaited_once()


class TestPublishConsume:
    async def test_round_trip(self, queue: RedisQueue) -> None:
        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()
        received = []

        async def _consume_one():
            async for _entry_id, wire in queue.consume(stop):
                received.append(wire)
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        assert received == [{"v": 1, "selector": "wf1"}]

    async def test_consume_yields_entry_id(self, queue: RedisQueue) -> None:
        """entry_id is needed for ack()/reclaim bookkeeping under acks_late."""
        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()
        received = []

        async def _consume_one():
            async for entry_id, _wire in queue.consume(stop):
                received.append(entry_id)
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        assert len(received) == 1
        assert isinstance(received[0], str)

    async def test_noack_leaves_no_pending(self, queue: RedisQueue) -> None:
        """NOACK reads must never populate the pending-entries list."""
        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()

        async def _consume_one():
            async for _entry_id, _wire in queue.consume(stop):
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        pending = await queue._client.xpending("abt:dispatch", "workers")
        assert pending["pending"] == 0

    async def test_multiple_consumers_split_work(self, queue: RedisQueue) -> None:
        """Competing consumers: N published events are split, not duplicated."""
        import orjson

        with patch("redis.asyncio.from_url", return_value=queue._client):
            queue2 = RedisQueue("redis://localhost:6379", consumer_name="worker-2")

        for i in range(6):
            await queue.publish({"v": 1, "selector": f"wf{i}"})

        async def _drain_available(q: RedisQueue, seen: list) -> None:
            resp = await q._client.xreadgroup(
                "workers", q._consumer_name, {"abt:dispatch": ">"}, count=100, block=100, noack=True
            )
            for _stream, entries in resp or []:
                for _id, fields in entries:
                    seen.append(orjson.loads(fields["data"]))

        await queue._ensure_group()
        seen1: list = []
        seen2: list = []
        # Each consumer reads once; whatever worker-1 doesn't take, worker-2 gets.
        await _drain_available(queue, seen1)
        await _drain_available(queue2, seen2)

        all_seen = seen1 + seen2
        assert len(all_seen) == 6
        assert len({w["selector"] for w in all_seen}) == 6  # no duplicates

    async def test_stop_flag_ends_consume_promptly(self, queue: RedisQueue) -> None:
        """consume() re-checks stop_flag once per BLOCK cycle — shrink it so the
        test proves "ends within ~one cycle", not "ends within the real 3s default"."""
        stop = asyncio.Event()

        async def _consume():
            async for _entry_id, _wire in queue.consume(stop):
                pass  # nothing published — should just exit on stop

        with patch("abt.watch.queue._BLOCK_MS", 100):
            task = asyncio.create_task(_consume())
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, timeout=2.0)

    async def test_malformed_entry_is_skipped_not_raised(self, queue: RedisQueue) -> None:
        await queue._client.xadd("abt:dispatch", {"data": "not json"})
        await queue.publish({"v": 1, "selector": "wf-good"})
        stop = asyncio.Event()
        received = []

        async def _consume_one():
            async for _entry_id, wire in queue.consume(stop):
                received.append(wire)
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        assert received == [{"v": 1, "selector": "wf-good"}]

    async def test_group_recreated_on_nogroup(self, queue: RedisQueue) -> None:
        """If the stream/group disappears (e.g. Redis restart), consume() recovers."""
        await queue._ensure_group()
        await queue._client.delete("abt:dispatch")
        queue._group_ready = False  # simulate the NOGROUP branch's own reset

        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()
        received = []

        async def _consume_one():
            async for _entry_id, wire in queue.consume(stop):
                received.append(wire)
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        assert received == [{"v": 1, "selector": "wf1"}]


class TestConsumeReadFailureStreak:
    async def test_streak_counts_failed_reads_and_resets_on_success(
        self, queue: RedisQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unreachable queue is retried forever inside consume(), so the streak is the only outage signal."""
        import abt.watch.queue as queue_module

        real_sleep = asyncio.sleep
        real_read = queue._consume_client.xreadgroup
        failures_left = MAX_CONSECUTIVE_QUEUE_FAILURES
        stop = asyncio.Event()
        seen: list[tuple[int, float | None]] = []

        async def flaky_read(*args: Any, **kwargs: Any) -> Any:
            nonlocal failures_left
            if failures_left:
                failures_left -= 1
                raise ConnectionError("queue unreachable")
            return await real_read(*args, **kwargs)

        async def fast_sleep(_seconds: float) -> None:
            streak = queue.read_streak
            seen.append((streak.consecutive_failures, streak.last_success_at))
            await real_sleep(0)

        await queue.publish({"v": 1, "selector": "wf1"})
        with (
            patch.object(queue._consume_client, "xreadgroup", flaky_read),
            patch.object(queue_module.asyncio, "sleep", fast_sleep),
            caplog.at_level(logging.INFO, logger="abt.watch.metrics"),
        ):
            async for _entry_id, _wire in queue.consume(stop):
                break

        assert [failures for failures, _ in seen] == list(range(1, MAX_CONSECUTIVE_QUEUE_FAILURES + 1))
        assert all(last_ok is None for _, last_ok in seen)
        assert queue.read_streak.consecutive_failures == 0
        assert queue.read_streak.last_success_at is not None
        metrics = [r.getMessage() for r in caplog.records if '"event":"queue_read_failed"' in r.getMessage()]
        assert len(metrics) == MAX_CONSECUTIVE_QUEUE_FAILURES


class TestMaxlenTrim:
    async def test_maxlen_caps_stream_length(self, queue: RedisQueue) -> None:
        for i in range(50):
            await queue.publish({"v": 1, "selector": f"wf{i}"})
        length = await queue._client.xlen("abt:dispatch")
        assert length <= 50  # approximate trim; just confirms it doesn't grow unbounded here

    async def test_custom_maxlen_is_used_by_publish(self) -> None:
        """--stream-maxlen must actually reach XADD, not just the constructor."""
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            q = RedisQueue("redis://localhost:6379", maxlen=500)
        with patch.object(q._client, "xadd", AsyncMock(return_value="1-0")) as mock_xadd:
            await q.publish({"v": 1, "selector": "wf1"})
        assert mock_xadd.call_args.kwargs["maxlen"] == 500
        await q.close()

    async def test_default_maxlen_is_10000(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            q = RedisQueue("redis://localhost:6379")
        assert q._maxlen == 10_000
        await q.close()


class TestDedupClaim:
    async def test_first_claim_succeeds_second_fails(self, queue: RedisQueue) -> None:
        assert await queue.dedup_claim("k1", cooldown_seconds=10.0) is not None
        assert await queue.dedup_claim("k1", cooldown_seconds=10.0) is None

    async def test_claim_expires_after_cooldown(self, queue: RedisQueue) -> None:
        assert await queue.dedup_claim("k1", cooldown_seconds=0.1) is not None
        await asyncio.sleep(0.2)
        assert await queue.dedup_claim("k1", cooldown_seconds=0.1) is not None

    async def test_zero_cooldown_disables_dedup_without_raising(self, queue: RedisQueue) -> None:
        """Regression: PX 0 is an invalid Redis expire time and SET would raise
        — --cooldown 0 must mean "dedup off", not "crash the triggerer"."""
        assert await queue.dedup_claim("k1", cooldown_seconds=0.0) is not None
        assert await queue.dedup_claim("k1", cooldown_seconds=0.0) is not None  # every claim succeeds

    async def test_negative_cooldown_disables_dedup_without_raising(self, queue: RedisQueue) -> None:
        assert await queue.dedup_claim("k1", cooldown_seconds=-1.0) is not None

    async def test_tiny_positive_cooldown_is_floored_not_truncated_to_zero(self, queue: RedisQueue) -> None:
        """int(0.0001 * 1000) == 0 would hit the same PX-0 Redis error; must floor to 1ms.

        Not asserting on a second claim here — whether it's still within the 1ms
        floor depends on how long the async Redis round-trip itself took, which
        would make the assertion flaky. The bug this guards is "must not raise".
        """
        assert await queue.dedup_claim("k1", cooldown_seconds=0.0001) is not None


class TestStatusRefs:
    """Tracks which messages hold a Slack thread status, so only the last one to finish clears it."""

    async def test_each_release_reports_how_many_other_messages_still_hold(self, queue: RedisQueue) -> None:
        for ts in ("1.0", "1.1", "1.2"):
            await queue.hold_status("C1:1.0", ts)

        assert [await queue.release_status("C1:1.0", ts) for ts in ("1.0", "1.1", "1.2")] == [2, 1, 0]

    async def test_releasing_again_or_without_a_hold_leaves_other_holds_alone(self, queue: RedisQueue) -> None:
        """A redelivered request releases twice, and a request whose hold never registered releases once without
        ever holding: neither may take away another message's hold, or the next clear lands too early."""
        await queue.hold_status("C1:1.0", "1.0")
        await queue.hold_status("C1:1.0", "1.1")

        assert await queue.release_status("C1:1.0", "1.0") == 1
        assert await queue.release_status("C1:1.0", "1.0") == 1
        assert await queue.release_status("C1:1.0", "9.9") == 1
        assert await queue.release_status("C1:1.0", "1.1") == 0

    async def test_holding_twice_for_one_message_counts_once(self, queue: RedisQueue) -> None:
        await queue.hold_status("C1:1.0", "1.0")
        await queue.hold_status("C1:1.0", "1.0")

        assert await queue.release_status("C1:1.0", "1.0") == 0

    async def test_threads_are_tracked_separately(self, queue: RedisQueue) -> None:
        await queue.hold_status("C1:1.0", "1.0")
        await queue.hold_status("C1:2.0", "2.0")

        assert await queue.release_status("C1:1.0", "1.0") == 0
        assert await queue.release_status("C1:2.0", "2.0") == 0

    async def test_a_hold_expires_so_a_crashed_worker_cannot_block_the_clear_forever(self, queue: RedisQueue) -> None:
        from abt.watch.queue import _STATUS_REF_TTL_SECONDS

        await queue.hold_status("C1:1.0", "1.0")

        ttl = await queue._client.ttl("abt:progress:status:C1:1.0")
        assert 0 < ttl <= _STATUS_REF_TTL_SECONDS

    async def test_an_emptied_thread_leaves_no_key_behind(self, queue: RedisQueue) -> None:
        await queue.hold_status("C1:1.0", "1.0")
        await queue.release_status("C1:1.0", "1.0")

        assert await queue._client.keys("abt:progress:status:*") == []


class TestLease:
    """Leader-election primitives backing watch/leader.py's LeaderElectedRunner."""

    async def test_acquire_succeeds_when_free(self, queue: RedisQueue) -> None:
        assert await queue.acquire_lease("g1", "holder-a", lease_seconds=10.0) is True

    async def test_second_acquire_fails_while_held(self, queue: RedisQueue) -> None:
        assert await queue.acquire_lease("g1", "holder-a", lease_seconds=10.0) is True
        assert await queue.acquire_lease("g1", "holder-b", lease_seconds=10.0) is False

    async def test_acquire_succeeds_after_expiry(self, queue: RedisQueue) -> None:
        assert await queue.acquire_lease("g1", "holder-a", lease_seconds=0.1) is True
        await asyncio.sleep(0.2)
        assert await queue.acquire_lease("g1", "holder-b", lease_seconds=10.0) is True

    async def test_renew_succeeds_for_true_holder(self, queue: RedisQueue) -> None:
        await queue.acquire_lease("g1", "holder-a", lease_seconds=0.2)
        assert await queue.renew_lease("g1", "holder-a", lease_seconds=10.0) is True
        # Extended TTL means the lease survives past the original short deadline.
        await asyncio.sleep(0.3)
        assert await queue.acquire_lease("g1", "holder-b", lease_seconds=10.0) is False

    async def test_renew_fails_for_wrong_holder(self, queue: RedisQueue) -> None:
        await queue.acquire_lease("g1", "holder-a", lease_seconds=10.0)
        assert await queue.renew_lease("g1", "holder-b", lease_seconds=10.0) is False

    async def test_renew_fails_when_no_lease_exists(self, queue: RedisQueue) -> None:
        assert await queue.renew_lease("g1", "holder-a", lease_seconds=10.0) is False

    async def test_release_frees_lease_for_true_holder(self, queue: RedisQueue) -> None:
        await queue.acquire_lease("g1", "holder-a", lease_seconds=10.0)
        await queue.release_lease("g1", "holder-a")
        assert await queue.acquire_lease("g1", "holder-b", lease_seconds=10.0) is True

    async def test_release_is_noop_for_wrong_holder(self, queue: RedisQueue) -> None:
        """Holder B releasing must never clear holder A's lease out from under it."""
        await queue.acquire_lease("g1", "holder-a", lease_seconds=10.0)
        await queue.release_lease("g1", "holder-b")  # must not raise, must not clear
        assert await queue.acquire_lease("g1", "holder-b", lease_seconds=10.0) is False

    async def test_release_never_raises_on_error(self, queue: RedisQueue) -> None:
        with patch.object(queue._client, "pipeline", side_effect=RuntimeError("redis down")):
            await queue.release_lease("g1", "holder-a")  # must not raise

    async def test_different_groups_have_independent_leases(self, queue: RedisQueue) -> None:
        assert await queue.acquire_lease("g1", "holder-a", lease_seconds=10.0) is True
        assert await queue.acquire_lease("g2", "holder-b", lease_seconds=10.0) is True


class TestRedisDeduper:
    async def test_delegates_to_queue(self, queue: RedisQueue) -> None:
        deduper = RedisDeduper(queue, cooldown_seconds=10.0)
        assert await deduper.claim("k1") is not None
        assert await deduper.claim("k1") is None

    async def test_release_lets_the_key_be_claimed_again(self, queue: RedisQueue) -> None:
        deduper = RedisDeduper(queue, cooldown_seconds=10.0)
        token = await deduper.claim("k1")
        assert token is not None
        await deduper.release("k1", token)
        assert await deduper.claim("k1") is not None

    async def test_late_release_does_not_delete_another_publishers_claim(self, queue: RedisQueue) -> None:
        """A's publish stalls past the cooldown, B claims the key, then A's publish fails:
        A's release must leave B's claim in place."""
        publisher_a = RedisDeduper(queue, cooldown_seconds=0.05)
        publisher_b = RedisDeduper(queue, cooldown_seconds=10.0)
        token_a = await publisher_a.claim("k1")
        assert token_a is not None
        await asyncio.sleep(0.1)  # A stalls; its claim expires
        token_b = await publisher_b.claim("k1")
        assert token_b is not None

        await publisher_a.release("k1", token_a)  # A's publish failed

        assert await publisher_b.claim("k1") is None  # B's claim still suppresses duplicates
        assert await queue._client.get("abt:dedup:k1") == token_b

    async def test_fails_open_on_error(self) -> None:
        broken_queue = object()  # no dedup_claim attribute -> AttributeError
        deduper = RedisDeduper(broken_queue, cooldown_seconds=10.0)  # type: ignore[arg-type]
        assert await deduper.claim("k1") is not None  # fail-open, not fail-closed

    async def test_fails_open_emits_metric(self) -> None:
        """Regression test: the fail-open path must be observable, not just a
        WARNING log line indistinguishable from a Redis blip that didn't cause a duplicate.
        Only the low-cardinality workflow/source_type go on the metric tag (the full key,
        including scope_id/thread_id/event_id, would be too high-cardinality for a
        Datadog log-metric facet) — the raw key still reaches the WARNING log for
        correlation."""
        broken_queue = object()
        deduper = RedisDeduper(broken_queue, cooldown_seconds=10.0)  # type: ignore[arg-type]
        with patch("abt.watch.queue.watch_metric") as mock_metric:
            assert await deduper.claim("wf1:slack:scope:thread:evt") is not None
        mock_metric.assert_called_once_with("dedup_claim_failed_open", workflow="wf1", source_type="slack")


class TestQueuePublisherSink:
    async def test_submit_publishes_and_counts(self, queue: RedisQueue) -> None:
        from abt.watch.models import DispatchRequest

        sink = QueuePublisherSink(queue)
        await sink.submit(DispatchRequest(selector="wf1"))
        stats = sink.stats()
        assert (stats["published"], stats["publish_failed"], stats["consecutive_publish_failures"]) == (1, 0, 0)
        assert stats["last_successful_publish_at"] is not None
        length = await queue._client.xlen("abt:dispatch")
        assert length == 1

    async def test_submit_failure_is_counted_and_reraised(self) -> None:
        from abt.watch.models import DispatchRequest

        class _BrokenQueue:
            async def publish(self, wire):
                raise ConnectionError("redis is down")

        sink = QueuePublisherSink(_BrokenQueue())  # type: ignore[arg-type]
        with pytest.raises(ConnectionError):
            await sink.submit(DispatchRequest(selector="wf1"))
        stats = sink.stats()
        assert (stats["published"], stats["publish_failed"], stats["consecutive_publish_failures"]) == (0, 1, 1)
        assert stats["last_successful_publish_at"] is None

    async def test_submit_retries_a_transient_failure_without_dropping_the_event(self) -> None:
        from abt.watch.models import DispatchRequest

        class _FlakyQueue:
            def __init__(self) -> None:
                self.calls = 0

            async def publish(self, wire):
                self.calls += 1
                if self.calls < 3:
                    raise ConnectionError("failover")
                return "1-0"

        flaky = _FlakyQueue()
        sink = QueuePublisherSink(flaky)  # type: ignore[arg-type]
        await sink.submit(DispatchRequest(selector="wf1"))
        stats = sink.stats()
        assert flaky.calls == 3
        assert (stats["published"], stats["publish_failed"], stats["consecutive_publish_failures"]) == (1, 0, 0)

    async def test_drain_is_noop(self, queue: RedisQueue) -> None:
        sink = QueuePublisherSink(queue)
        await sink.drain()  # must not raise / must not block


class TestHygieneSweep:
    """Tests the sweep's own decision logic via a mocked consumer list — fakeredis
    doesn't correctly emulate NOACK's "never enters the PEL" semantics (it reports
    pending=1 for a NOACK read where real Redis reports 0), so driving this through
    a real read/NOACK round-trip would test fakeredis's gap, not the sweep."""

    async def test_sweep_removes_idle_consumer_with_zero_pending(self, queue: RedisQueue) -> None:
        await queue._ensure_group()
        with (
            patch.object(
                queue._client,
                "xinfo_consumers",
                AsyncMock(return_value=[{"name": "stale-consumer", "pending": 0, "idle": 999_999_999}]),
            ),
            patch.object(queue._client, "xgroup_delconsumer", AsyncMock()) as delconsumer,
        ):
            await queue.hygiene_sweep()
            delconsumer.assert_awaited_once_with("abt:dispatch", "workers", "stale-consumer")

    async def test_sweep_keeps_idle_consumer_with_pending_work(self, queue: RedisQueue) -> None:
        """An idle-but-not-empty consumer must never be deleted — DELCONSUMER makes
        its pending entries unclaimable (Redis docs)."""
        await queue._ensure_group()
        with (
            patch.object(
                queue._client,
                "xinfo_consumers",
                AsyncMock(return_value=[{"name": "busy-consumer", "pending": 3, "idle": 999_999_999}]),
            ),
            patch.object(queue._client, "xgroup_delconsumer", AsyncMock()) as delconsumer,
        ):
            await queue.hygiene_sweep()
            delconsumer.assert_not_awaited()

    async def test_sweep_keeps_recently_active_consumer(self, queue: RedisQueue) -> None:
        await queue._ensure_group()
        with (
            patch.object(
                queue._client,
                "xinfo_consumers",
                AsyncMock(return_value=[{"name": "active-consumer", "pending": 0, "idle": 1}]),
            ),
            patch.object(queue._client, "xgroup_delconsumer", AsyncMock()) as delconsumer,
        ):
            await queue.hygiene_sweep()
            delconsumer.assert_not_awaited()

    async def test_sweep_never_removes_self(self, queue: RedisQueue) -> None:
        await queue._ensure_group()
        with (
            patch.object(
                queue._client,
                "xinfo_consumers",
                AsyncMock(return_value=[{"name": queue._consumer_name, "pending": 0, "idle": 999_999_999}]),
            ),
            patch.object(queue._client, "xgroup_delconsumer", AsyncMock()) as delconsumer,
        ):
            await queue.hygiene_sweep()
            delconsumer.assert_not_awaited()

    async def test_sweep_tolerates_missing_stream(self, queue: RedisQueue) -> None:
        """No stream/group yet: sweep must not raise."""
        await queue.hygiene_sweep()  # must not raise


@pytest.fixture
async def acks_late_queue():
    """A RedisQueue with acks_late=True, short reclaim/completed thresholds for fast tests."""
    import fakeredis.aioredis as fakeredis_aioredis

    fake_client = fakeredis_aioredis.FakeRedis(decode_responses=True)
    with patch("redis.asyncio.from_url", return_value=fake_client):
        q = RedisQueue(
            "redis://localhost:6379",
            consumer_name="worker-1",
            acks_late=True,
            max_deliveries=2,
            reclaim_idle_seconds=0.05,
            completed_ttl_seconds=10.0,
        )
    yield q
    await q.close()


class TestAcksLate:
    async def test_acks_late_read_leaves_entry_pending_until_ack(self, acks_late_queue: RedisQueue) -> None:
        queue = acks_late_queue
        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()
        entry_ids = []

        async def _consume_one():
            async for entry_id, _wire in queue.consume(stop):
                entry_ids.append(entry_id)
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        pending = await queue._client.xpending("abt:dispatch", "workers")
        assert pending["pending"] == 1

        await queue.ack(entry_ids[0])
        pending = await queue._client.xpending("abt:dispatch", "workers")
        assert pending["pending"] == 0

    async def test_ack_is_noop_for_none(self, acks_late_queue: RedisQueue) -> None:
        await acks_late_queue.ack(None)  # must not raise

    async def test_mark_completed_then_is_completed(self, acks_late_queue: RedisQueue) -> None:
        queue = acks_late_queue
        assert await queue.is_completed("job-1") is False
        await queue.mark_completed("job-1")
        assert await queue.is_completed("job-1") is True

    async def test_reclaim_pending_is_noop_when_acks_late_off(self, queue: RedisQueue) -> None:
        reclaimed = [item async for item in queue.reclaim_pending()]
        assert reclaimed == []

    async def test_reclaim_pending_redelivers_idle_entry(self, acks_late_queue: RedisQueue) -> None:
        queue = acks_late_queue
        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()

        async def _consume_one():
            async for _entry_id, _wire in queue.consume(stop):
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)  # read but never acked
        await asyncio.sleep(0.1)  # exceed reclaim_idle_seconds=0.05

        reclaimed = [item async for item in queue.reclaim_pending()]
        assert len(reclaimed) == 1
        _entry_id, wire, delivery_count = reclaimed[0]
        assert wire == {"v": 1, "selector": "wf1"}
        assert delivery_count == 2  # first delivery (read) + this reclaim

    async def test_reclaim_pending_dead_letters_past_max_deliveries(self, acks_late_queue: RedisQueue) -> None:
        """max_deliveries=2 on the fixture: a third idle sighting must dead-letter, not redeliver."""
        queue = acks_late_queue
        await queue.publish({"v": 1, "selector": "wf1"})
        stop = asyncio.Event()

        async def _consume_one():
            async for _entry_id, _wire in queue.consume(stop):
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        await asyncio.sleep(0.1)
        first = [item async for item in queue.reclaim_pending()]
        assert len(first) == 1  # delivery_count 2, still under max_deliveries

        await asyncio.sleep(0.1)
        second = [item async for item in queue.reclaim_pending()]
        assert second == []  # delivery_count would be 3, exceeds max_deliveries=2 -> dead-lettered

        dlq_length = await queue._client.xlen("abt:dispatch:dlq")
        assert dlq_length == 1
        pending = await queue._client.xpending("abt:dispatch", "workers")
        assert pending["pending"] == 0  # dead_letter() acked the source entry

    async def test_consume_claims_only_what_the_caller_can_start(self, acks_late_queue: RedisQueue) -> None:
        """A busy worker must claim only what it can start; otherwise idle entries are reclaimed by other
        workers and burn their delivery budget while merely waiting their turn."""
        queue = acks_late_queue
        for i in range(8):
            await queue.publish({"v": 1, "selector": f"wf{i}"})
        stop = asyncio.Event()

        async def take(n: int) -> list[str]:
            got: list[str] = []
            async for _entry_id, wire in queue.consume(stop, batch_size=lambda: 2):
                got.append(wire["selector"])
                if len(got) == n:
                    break
            return got

        assert await asyncio.wait_for(take(2), timeout=5.0) == ["wf0", "wf1"]

        assert (await queue._client.xpending("abt:dispatch", "workers"))["pending"] == 2  # not a full batch of 8

    async def test_consume_claims_nothing_while_the_caller_has_no_capacity(self, acks_late_queue: RedisQueue) -> None:
        queue = acks_late_queue
        await queue.publish({"v": 1, "selector": "wf0"})
        stop = asyncio.Event()
        capacity = {"free": 0}

        async def first() -> str:
            async for _entry_id, wire in queue.consume(stop, batch_size=lambda: capacity["free"]):
                return wire["selector"]
            return ""

        await queue._ensure_group()  # a consumer that never had capacity has not created it yet
        task = asyncio.create_task(first())
        await asyncio.sleep(0.4)
        assert not task.done()
        assert (await queue._client.xpending("abt:dispatch", "workers"))["pending"] == 0

        capacity["free"] = 1
        assert await asyncio.wait_for(task, timeout=5.0) == "wf0"

    async def _reach_dead_letter_threshold(self, queue: RedisQueue) -> None:
        await queue.publish({"v": 1, "kind": "agent", "agent": "a", "run_id": "r1", "input": "x"})
        stop = asyncio.Event()

        async def _consume_one():
            async for _entry_id, _wire in queue.consume(stop):
                stop.set()
                break

        await asyncio.wait_for(_consume_one(), timeout=5.0)
        await asyncio.sleep(0.1)
        assert len([i async for i in queue.reclaim_pending()]) == 1  # delivery 2, under max_deliveries=2
        await asyncio.sleep(0.1)

    async def test_an_entry_whose_work_is_still_alive_is_not_dead_lettered(self, acks_late_queue: RedisQueue) -> None:
        """A long run deferred on every reclaim burns deliveries; past the cap it must stay pending, not hit the DLQ."""
        queue = acks_late_queue
        await self._reach_dead_letter_threshold(queue)
        told: list[dict] = []

        async def alive(wire: dict) -> bool:
            return True

        async def on_dead_letter(wire: dict) -> None:
            told.append(wire)

        assert [i async for i in queue.reclaim_pending(is_live=alive, on_dead_letter=on_dead_letter)] == []

        assert await queue._client.xlen("abt:dispatch:dlq") == 0
        assert (await queue._client.xpending("abt:dispatch", "workers"))["pending"] == 1
        assert told == []

    async def test_an_entry_this_consumer_is_executing_is_never_dead_lettered(
        self, acks_late_queue: RedisQueue
    ) -> None:
        queue = acks_late_queue
        await self._reach_dead_letter_threshold(queue)
        entry_id = (await queue._client.xpending_range("abt:dispatch", "workers", min="-", max="+", count=1))[0][
            "message_id"
        ]

        assert [i async for i in queue.reclaim_pending(is_owned=lambda eid: eid == entry_id)] == []

        assert await queue._client.xlen("abt:dispatch:dlq") == 0
        assert (await queue._client.xpending("abt:dispatch", "workers"))["pending"] == 1

    async def test_keep_claimed_holds_an_entry_past_the_reclaim_window(self, acks_late_queue: RedisQueue) -> None:
        queue = acks_late_queue
        queue._max_deliveries = 100  # fakeredis counts every XCLAIM JUSTID as a delivery; real Redis does not
        await queue.publish({"v": 1, "selector": "long-job"})
        stop = asyncio.Event()
        async for eid, _wire in queue.consume(stop):
            entry_id = eid
            break

        for _ in range(6):  # 0.3s of "running", six times the 0.05s reclaim window
            await asyncio.sleep(0.05)
            await queue.keep_claimed({entry_id})
            assert [i async for i in queue.reclaim_pending()] == []

        await asyncio.sleep(0.1)  # the worker stops refreshing, as a crashed one does
        assert [eid for eid, _w, _n in [i async for i in queue.reclaim_pending()]] == [entry_id]

    async def test_keep_claimed_leaves_an_entry_another_worker_reclaimed_with_that_worker(
        self, acks_late_queue: RedisQueue
    ) -> None:
        stalled = acks_late_queue
        stalled._max_deliveries = 100
        await stalled.publish({"v": 1, "selector": "long-job"})
        async for eid, _wire in stalled.consume(asyncio.Event()):
            entry_id = eid
            break
        await asyncio.sleep(0.1)
        replacement = RedisQueue.__new__(RedisQueue)
        replacement.__dict__.update(stalled.__dict__)
        replacement._consumer_name = "worker-2"
        assert [e async for e, _w, _n in replacement.reclaim_pending()] == [entry_id]

        await stalled.keep_claimed({entry_id})  # the stalled worker wakes up and refreshes

        pending = await stalled._client.xpending_range("abt:dispatch", "workers", min="-", max="+", count=1)
        assert pending[0]["consumer"] == "worker-2"

    async def test_keep_claimed_refreshes_every_in_flight_entry_among_other_pending_ones(
        self, acks_late_queue: RedisQueue
    ) -> None:
        queue = acks_late_queue
        queue._max_deliveries = 100
        for i in range(12):  # past ten entries in one millisecond, stream ids stop sorting as strings
            await queue.publish({"v": 1, "selector": f"job-{i}"})
        delivered: list[str] = []
        async for eid, _wire in queue.consume(asyncio.Event()):
            delivered.append(eid)
            if len(delivered) == 12:
                break
        running = {delivered[0], delivered[2], delivered[11]}  # the entries between them are pending, not running

        await asyncio.sleep(0.1)
        await queue.keep_claimed(running)

        idle = {
            row["message_id"]: row["time_since_delivered"]
            for row in await queue._client.xpending_range("abt:dispatch", "workers", min="-", max="+", count=20)
        }
        assert all(idle[eid] < 50 for eid in running)
        assert all(idle[eid] >= 50 for eid in delivered if eid not in running)

    async def test_a_dead_lettered_entry_is_reported_to_its_owner_so_it_can_fail_the_work(
        self, acks_late_queue: RedisQueue
    ) -> None:
        queue = acks_late_queue
        await self._reach_dead_letter_threshold(queue)
        told: list[dict] = []

        async def alive(wire: dict) -> bool:
            return False

        async def on_dead_letter(wire: dict) -> None:
            told.append(wire)

        assert [i async for i in queue.reclaim_pending(is_live=alive, on_dead_letter=on_dead_letter)] == []

        assert await queue._client.xlen("abt:dispatch:dlq") == 1
        assert [w["run_id"] for w in told] == ["r1"]

    async def test_dead_letter_writes_reason_and_delivery_count(self, acks_late_queue: RedisQueue) -> None:
        queue = acks_late_queue
        await queue.dead_letter("1-0", {"v": 1, "selector": "wf1"}, delivery_count=5, reason="max_deliveries_exceeded")
        entries = await queue._client.xrange("abt:dispatch:dlq")
        assert len(entries) == 1
        _id, fields = entries[0]
        assert fields["reason"] == "max_deliveries_exceeded"
        assert fields["delivery_count"] == "5"
        assert fields["original_id"] == "1-0"

    async def test_malformed_entry_is_dead_lettered_not_left_pending_forever(self, acks_late_queue: RedisQueue) -> None:
        """Under acks_late, an unparseable entry must not sit in the PEL getting
        redelivered on every reclaim sweep — it should be quarantined to the DLQ."""
        queue = acks_late_queue
        await queue._client.xadd("abt:dispatch", {"data": "not json"})
        stop = asyncio.Event()

        async def _consume():
            async for _entry_id, _wire in queue.consume(stop):
                pass  # malformed entries are quarantined, never yielded

        with patch("abt.watch.queue._BLOCK_MS", 100):
            task = asyncio.create_task(_consume())
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, timeout=2.0)

        pending = await queue._client.xpending("abt:dispatch", "workers")
        assert pending["pending"] == 0
        dlq_length = await queue._client.xlen("abt:dispatch:dlq")
        assert dlq_length == 1
        entries = await queue._client.xrange("abt:dispatch:dlq")
        assert entries[0][1]["reason"] == "malformed"

    async def test_reclaim_pending_finds_nothing_after_malformed_entry_quarantined(
        self, acks_late_queue: RedisQueue
    ) -> None:
        """consume() already quarantines a malformed entry before it can go idle long
        enough to be reclaimed; reclaim_pending() must find nothing left pending."""
        queue = acks_late_queue
        await queue._client.xadd("abt:dispatch", {"data": "not json"})
        stop = asyncio.Event()

        async def _consume():
            async for _entry_id, _wire in queue.consume(stop):
                pass

        with patch("abt.watch.queue._BLOCK_MS", 100):
            task = asyncio.create_task(_consume())
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, timeout=2.0)

        await asyncio.sleep(0.1)  # exceed reclaim_idle_seconds=0.05
        reclaimed = [item async for item in queue.reclaim_pending()]
        assert reclaimed == []


class TestDeliveryCounts:
    async def test_maps_each_id_to_its_own_count_not_a_shared_range(self, acks_late_queue: RedisQueue) -> None:
        """One xpending_range per id, not a single min/max span: a redelivered id must
        report its own times_delivered even when another id in the same batch never
        got redelivered at all."""
        queue = acks_late_queue
        await queue.publish({"v": 1, "selector": "wf-a"})
        await queue.publish({"v": 2, "selector": "wf-b"})
        stop = asyncio.Event()
        entry_ids: list[str] = []

        async def _consume_two():
            async for entry_id, _wire in queue.consume(stop):
                entry_ids.append(entry_id)
                if len(entry_ids) == 2:
                    stop.set()
                    break

        await asyncio.wait_for(_consume_two(), timeout=5.0)
        # Bump only the first entry's delivery count, leaving the second untouched.
        await queue._client.xclaim("abt:dispatch", "workers", "worker-1", min_idle_time=0, message_ids=[entry_ids[0]])

        counts = await queue._delivery_counts(entry_ids)
        assert counts[entry_ids[0]] == 2
        assert counts[entry_ids[1]] == 1


class TestLag:
    async def test_lag_counts_entries_published_after_the_last_read(self, queue: RedisQueue) -> None:
        await queue.publish({"v": 1, "selector": "wf0"})
        stop = asyncio.Event()
        async for _entry_id, _wire in queue.consume(stop):
            stop.set()
        for i in range(1, 3):
            await queue.publish({"v": 1, "selector": f"wf{i}"})
        assert await queue.lag() == 2

    async def test_lag_is_backlog_not_stream_length(self, queue: RedisQueue) -> None:
        """Entries stay in the stream after they are read, so XLEN is history; lag drops to 0."""
        await queue.publish({"v": 1, "selector": "wf"})
        stop = asyncio.Event()
        async for _entry_id, _wire in queue.consume(stop):
            stop.set()
        assert await queue._client.xlen("abt:dispatch") == 1
        assert await queue.lag() == 0

    async def test_lag_is_none_without_a_group(self, queue: RedisQueue) -> None:
        assert await queue.lag() is None


class TestUnreadOverflow:
    """A MAXLEN trim drops unread jobs and Redis then counts them as read, so only the publisher can flag it."""

    @pytest.fixture
    def capped(self, queue: RedisQueue) -> RedisQueue:
        queue._maxlen = 2
        return queue

    # fakeredis trims exactly and reports a group lag that diverges from Redis after a trim, so the group
    # is stubbed with the values Redis returns (verified against a real server).
    @pytest.mark.parametrize(("lag", "flagged"), [(1, False), (2, True), (150, True)])
    async def test_unread_backlog_at_the_cap_is_flagged(self, capped: RedisQueue, lag: int, flagged: bool) -> None:
        with (
            patch.object(capped._client, "xinfo_groups", AsyncMock(return_value=[{"name": "workers", "lag": lag}])),
            patch("abt.watch.queue.watch_metric") as metric,
        ):
            await capped.publish({"v": 1, "selector": "wf"})
        if flagged:
            metric.assert_called_once_with("queue_overflow", unread=lag, maxlen=2)
        else:
            metric.assert_not_called()

    async def test_no_consumer_group_counts_the_whole_stream(self, capped: RedisQueue) -> None:
        with patch("abt.watch.queue.watch_metric") as metric:
            await capped.publish({"v": 1, "selector": "wf0"})
            metric.assert_not_called()
            await capped.publish({"v": 1, "selector": "wf1"})
        metric.assert_called_once_with("queue_overflow", unread=2, maxlen=2)

    async def test_another_applications_group_does_not_hide_the_overflow(self, capped: RedisQueue) -> None:
        """Our group will start at 0, so without it every retained entry is unread, whatever other groups exist."""
        await capped._client.xgroup_create("abt:dispatch", "someone-else", id="$", mkstream=True)
        with patch("abt.watch.queue.watch_metric") as metric:
            for i in range(2):
                await capped.publish({"v": 1, "selector": f"wf{i}"})
        metric.assert_called_once_with("queue_overflow", unread=2, maxlen=2)

    async def test_the_log_is_throttled_but_every_overflowing_publish_gets_a_metric(
        self, capped: RedisQueue, caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            patch.object(capped._client, "xinfo_groups", AsyncMock(return_value=[{"name": "workers", "lag": 9}])),
            patch("abt.watch.queue.watch_metric") as metric,
            caplog.at_level(logging.ERROR, logger="abt.watch.queue"),
        ):
            for i in range(3):
                await capped.publish({"v": 1, "selector": f"wf{i}"})
        assert metric.call_count == 3
        assert len([r for r in caplog.records if "stream cap" in r.getMessage()]) == 1


class TestDeadLetterReplay:
    async def _park(self, queue: RedisQueue, wire: dict[str, Any], entry: str = "1-0") -> None:
        await queue.dead_letter(entry, wire, delivery_count=5, reason="max_deliveries")

    async def test_lists_entries_oldest_first_with_their_metadata(self, queue: RedisQueue) -> None:
        await self._park(queue, {"v": 1, "selector": "wf-a"}, "1-0")
        await self._park(queue, {"v": 1, "selector": "wf-b"}, "2-0")
        letters = await queue.dead_letters()
        assert [letter.wire["selector"] for letter in letters] == ["wf-a", "wf-b"]
        assert (letters[0].delivery_count, letters[0].reason, letters[0].original_id) == (5, "max_deliveries", "1-0")
        assert len(await queue.dead_letters(limit=1)) == 1

    async def test_a_non_json_payload_is_listed_with_an_empty_wire(self, queue: RedisQueue) -> None:
        await queue._client.xadd("abt:dispatch:dlq", {"data": "not json", "reason": "malformed"})
        [letter] = await queue.dead_letters()
        assert letter.wire == {}

    async def test_replay_requeues_the_job_and_removes_it_from_the_dlq(self, queue: RedisQueue) -> None:
        await self._park(queue, {"v": 1, "selector": "wf", "dedup_key": "k"})
        result = await queue.replay_dead_letters()
        assert len(result.replayed) == 1 and result.skipped == {}
        assert await queue.dlq_depth() == 0
        [(_id, fields)] = await queue._client.xrange("abt:dispatch")
        assert orjson.loads(fields["data"]) == {"v": 1, "selector": "wf", "dedup_key": "k"}

    async def test_replayed_job_gets_a_fresh_delivery_budget(self, acks_late_queue: RedisQueue) -> None:
        await self._park(acks_late_queue, {"v": 1, "selector": "wf"})
        await acks_late_queue.replay_dead_letters()
        stop = asyncio.Event()
        delivered: list[str] = []
        async for entry_id, _wire in acks_late_queue.consume(stop):
            delivered.append(entry_id)
            stop.set()
        assert (await acks_late_queue._delivery_counts(delivered))[delivered[0]] == 1

    async def test_replay_by_id_leaves_the_others_and_reports_unknown_ids(self, queue: RedisQueue) -> None:
        await self._park(queue, {"v": 1, "selector": "wf-a"}, "1-0")
        await self._park(queue, {"v": 1, "selector": "wf-b"}, "2-0")
        first, _second = await queue.dead_letters()
        result = await queue.replay_dead_letters(entry_ids=[first.entry_id, "9-9"])
        assert result.replayed == [first.entry_id]
        assert result.skipped == {"9-9": "not in the dead-letter stream"}
        assert await queue.dlq_depth() == 1

    async def test_replay_limit_takes_the_oldest(self, queue: RedisQueue) -> None:
        for i in range(3):
            await self._park(queue, {"v": 1, "selector": f"wf{i}"}, f"{i + 1}-0")
        result = await queue.replay_dead_letters(limit=2)
        assert len(result.replayed) == 2
        [left] = await queue.dead_letters()
        assert left.wire["selector"] == "wf2"

    @pytest.mark.parametrize("kind", ["agent", "agent_vars"])
    async def test_an_invoke_api_run_stays_parked(self, queue: RedisQueue, kind: str) -> None:
        await self._park(queue, {"v": 1, "kind": kind, "agent": "a", "run_id": "r", "input": "x"})
        result = await queue.replay_dead_letters()
        assert result.replayed == []
        assert "invoke-API run" in next(iter(result.skipped.values()))
        assert await queue.dlq_depth() == 1
        assert await queue._client.xlen("abt:dispatch") == 0

    async def test_a_quarantined_malformed_entry_stays_parked(self, acks_late_queue: RedisQueue) -> None:
        await acks_late_queue._client.xadd("abt:dispatch", {"data": "not json"})
        stop = asyncio.Event()

        async def _consume() -> None:
            async for _entry_id, _wire in acks_late_queue.consume(stop):
                pass  # quarantined by consume(), never yielded

        with patch("abt.watch.queue._BLOCK_MS", 100):
            task = asyncio.create_task(_consume())
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, timeout=2.0)
        assert await acks_late_queue.dlq_depth() == 1
        result = await acks_late_queue.replay_dead_letters()
        assert result.replayed == []
        assert "malformed payload" in next(iter(result.skipped.values()))
        assert await acks_late_queue.dlq_depth() == 1
        assert await acks_late_queue._client.xlen("abt:dispatch") == 1  # only the original bad entry, nothing new

    async def test_a_publish_failure_keeps_the_entry_in_the_dlq(self, queue: RedisQueue) -> None:
        await self._park(queue, {"v": 1, "selector": "wf"})
        with patch.object(queue, "publish", AsyncMock(side_effect=ConnectionError("down"))):
            with pytest.raises(ConnectionError):
                await queue.replay_dead_letters()
        assert await queue.dlq_depth() == 1


class TestDlqDepth:
    async def test_counts_dead_lettered_entries(self, queue: RedisQueue) -> None:
        assert await queue.dlq_depth() == 0
        await queue.dead_letter("1-0", {"v": 1, "selector": "wf"}, delivery_count=5, reason="max_deliveries")
        assert await queue.dlq_depth() == 1


class TestImportGuard:
    def test_missing_dependency_raises_helpful_error(self) -> None:
        with patch.dict("sys.modules", {"redis": None, "redis.asyncio": None, "redis.exceptions": None}):
            with pytest.raises(ImportError, match="queue' extra"):
                RedisQueue("redis://localhost:6379")


class TestAcksLateTimingValidation:
    """The completed_ttl_seconds > reclaim_idle_seconds invariant must hold for every
    caller of RedisQueue, not just `abt watch consume`:
    a project constructing RedisQueue directly (or through the SDK builder) never went
    through the CLI's own pre-check."""

    def test_rejects_completed_ttl_not_greater_than_reclaim_idle(self) -> None:
        with pytest.raises(ValueError, match="completed_ttl_seconds"):
            RedisQueue(
                "redis://localhost:6379",
                acks_late=True,
                reclaim_idle_seconds=300.0,
                completed_ttl_seconds=300.0,
            )

    def test_ok_when_acks_late_is_off_even_with_bad_ordering(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            RedisQueue(
                "redis://localhost:6379",
                acks_late=False,
                reclaim_idle_seconds=300.0,
                completed_ttl_seconds=1.0,
            )

    def test_ok_when_completed_ttl_exceeds_reclaim_idle(self) -> None:
        import fakeredis.aioredis as fakeredis_aioredis

        with patch("redis.asyncio.from_url", return_value=fakeredis_aioredis.FakeRedis(decode_responses=True)):
            RedisQueue(
                "redis://localhost:6379",
                acks_late=True,
                reclaim_idle_seconds=300.0,
                completed_ttl_seconds=600.0,
            )

    @pytest.mark.parametrize("reclaim", [0, -5.0])
    def test_a_non_positive_reclaim_window_is_rejected(self, reclaim: float) -> None:
        from abt.watch.queue import validate_acks_late_timings

        with pytest.raises(ValueError, match="reclaim_idle_seconds must be greater than 0"):
            validate_acks_late_timings(acks_late=True, reclaim_idle_seconds=reclaim, completed_ttl_seconds=600.0)
        validate_acks_late_timings(acks_late=False, reclaim_idle_seconds=reclaim, completed_ttl_seconds=600.0)

    def test_validate_acks_late_timings_standalone(self) -> None:
        from abt.watch.queue import validate_acks_late_timings

        validate_acks_late_timings(acks_late=False, reclaim_idle_seconds=300.0, completed_ttl_seconds=1.0)
        validate_acks_late_timings(acks_late=True, reclaim_idle_seconds=300.0, completed_ttl_seconds=600.0)
        with pytest.raises(ValueError):
            validate_acks_late_timings(acks_late=True, reclaim_idle_seconds=300.0, completed_ttl_seconds=300.0)
