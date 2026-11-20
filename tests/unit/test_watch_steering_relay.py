"""Messages sent while a worker runs a thread reach its agent through Redis (`abt watch produce` -> `consume`)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import fakeredis
import fakeredis.aioredis as fakeredis_aioredis
import pytest

from abt.contracts.steering import set_steering_relay, steering_scope
from abt.watch.models import DispatchRequest, TriggerEvent
from abt.watch.queue import QueuePublisherSink, RedisQueue
from abt.watch.steering_relay import RedisSteeringRelay

THREAD = "slack:C1:100.0"


def _queue(server: fakeredis.FakeServer, name: str) -> RedisQueue:
    client = fakeredis_aioredis.FakeRedis(server=server, decode_responses=True)
    with patch("redis.asyncio.from_url", return_value=client):
        return RedisQueue("redis://localhost:6379", consumer_name=name)


@pytest.fixture
async def cluster() -> AsyncIterator[tuple[RedisQueue, RedisQueue]]:
    """A producer's queue and a worker's queue on one Redis."""
    server = fakeredis.FakeServer()
    producer, worker = _queue(server, "producer"), _queue(server, "worker-1")
    yield producer, worker
    await producer.close()
    await worker.close()


@pytest.fixture(autouse=True)
def _no_relay() -> AsyncIterator[None]:
    yield
    set_steering_relay(None)


def _request(text: str, *, event_type: str = "thread_reply", ts: str = "101.0", **event: Any) -> DispatchRequest:
    trigger = TriggerEvent(
        source_type="slack", event_type=event_type, scope_id="C1", thread_id="100.0", text=text, event_id=ts, **event
    )
    return DispatchRequest(
        selector="wf1", vars={"message": text}, dedup_key=f"wf1:{ts}", event=dataclasses.asdict(trigger)
    )


async def _stream_length(queue: RedisQueue) -> int:
    return int(await queue.client.xlen("abt:dispatch"))


class TestInbox:
    async def test_a_message_for_a_thread_nobody_runs_is_not_taken(self, cluster: Any) -> None:
        producer, _ = cluster
        assert not await producer.steer_push(THREAD, {"text": "hi"})

    async def test_a_claimed_thread_takes_messages_in_order(self, cluster: Any) -> None:
        producer, worker = cluster
        assert await worker.steer_claim(THREAD, "w1", 30)
        assert await producer.steer_push(THREAD, {"text": "a"})
        assert await producer.steer_push(THREAD, {"text": "b"})
        assert [w["text"] for _, w in await worker.steer_take(THREAD)] == ["a", "b"]
        assert await worker.steer_take(THREAD) == []

    async def test_only_one_worker_holds_a_thread(self, cluster: Any) -> None:
        _, worker = cluster
        assert await worker.steer_claim(THREAD, "w1", 30)
        assert not await worker.steer_claim(THREAD, "w2", 30)
        assert not await worker.steer_renew(THREAD, "w2", 30)
        assert await worker.steer_renew(THREAD, "w1", 30)

    async def test_a_released_thread_sends_messages_to_the_stream_again(self, cluster: Any) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)
        assert await worker.steer_release(THREAD, "w2")  # not the holder: nothing to release
        assert await producer.steer_push(THREAD, {"text": "a"})
        assert not await worker.steer_release(THREAD, "w1")  # a message is waiting: the claim stays
        assert await producer.steer_push(THREAD, {"text": "b"})
        for raw, _wire in await worker.steer_take(THREAD):
            await worker.steer_done(THREAD, raw)
        assert await worker.steer_release(THREAD, "w1")
        assert not await producer.steer_push(THREAD, {"text": "c"})

    async def test_a_claim_is_kept_while_a_message_is_on_the_processing_list(self, cluster: Any) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)
        await producer.steer_push(THREAD, {"text": "a"})
        [(raw, _)] = await worker.steer_take(THREAD)
        assert not await worker.steer_release(THREAD, "w1")
        assert await producer.steer_push(THREAD, {"text": "b"})  # still routed to the worker that holds it
        await worker.steer_done(THREAD, raw)
        assert not await worker.steer_release(THREAD, "w1")  # "b" is still in the inbox
        [(raw_b, _)] = await worker.steer_take(THREAD)
        await worker.steer_done(THREAD, raw_b)
        assert await worker.steer_release(THREAD, "w1")
        assert not await producer.steer_push(THREAD, {"text": "c"})

    async def test_a_requeued_inbox_expires_like_a_pushed_one(self, cluster: Any) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)
        await producer.steer_push(THREAD, {"text": "a"})
        await worker.steer_take(THREAD)
        inbox = f"abt:steer:{{{THREAD}}}:inbox"
        assert await worker.client.exists(inbox) == 0

        assert await worker.steer_requeue(THREAD) == 1

        assert 0 < await worker.client.ttl(inbox) <= 3600

    async def test_a_read_that_fails_part_way_keeps_what_it_already_moved(self, cluster: Any) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)
        for text in ("a", "b"):
            await producer.steer_push(THREAD, {"text": text})
        real_lmove = worker.client.lmove
        calls = 0

        async def flaky(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ConnectionError("redis blip")
            return await real_lmove(*args, **kwargs)

        with patch.object(worker.client, "lmove", side_effect=flaky):
            taken = await worker.steer_take(THREAD)

        assert [w["text"] for _, w in taken] == ["a"]
        assert await worker.client.llen(f"abt:steer:{{{THREAD}}}:processing") == 1
        assert await worker.client.llen(f"abt:steer:{{{THREAD}}}:inbox") == 1


class TestProducerSink:
    async def test_a_reply_for_a_running_thread_goes_to_its_worker_not_the_stream(self, cluster: Any) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)
        sink = QueuePublisherSink(producer)

        await sink.submit(_request("found it myself"))

        assert await _stream_length(producer) == 0
        [(_, wire)] = await worker.steer_take(THREAD)
        assert DispatchRequest.from_wire(wire).event["text"] == "found it myself"
        assert sink.stats()["steered"] == 1

    @pytest.mark.parametrize(
        "request_",
        [
            _request("hi", event_type="reaction_added"),
            _request("see image", raw={"files": [{"id": "F1"}]}),
            _request(""),
        ],
        ids=["not a chat message", "attachments", "no text"],
    )
    async def test_other_events_for_a_running_thread_are_published(
        self, cluster: Any, request_: DispatchRequest
    ) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)

        await QueuePublisherSink(producer).submit(request_)

        assert await _stream_length(producer) == 1

    async def test_a_thread_nobody_runs_is_published(self, cluster: Any) -> None:
        producer, _ = cluster
        await QueuePublisherSink(producer).submit(_request("first"))
        assert await _stream_length(producer) == 1

    async def test_a_redis_error_while_handing_over_falls_back_to_the_stream(self, cluster: Any) -> None:
        producer, _ = cluster
        with patch.object(producer, "steer_push", side_effect=ConnectionError("down")):
            await QueuePublisherSink(producer).submit(_request("hi"))
        assert await _stream_length(producer) == 1


class TestRelay:
    @staticmethod
    def _relay(
        worker: RedisQueue, handled: list[dict[str, Any]], *, claim_ttl_seconds: float = 5
    ) -> RedisSteeringRelay:
        async def handle(wire: dict[str, Any], done: Any) -> None:
            handled.append(wire)
            await done()

        return RedisSteeringRelay(
            worker, handle, poll_seconds=0.01, claim_ttl_seconds=claim_ttl_seconds, claim_retry_seconds=0.02
        )

    async def test_a_message_sent_during_the_run_reaches_the_worker(self, cluster: Any) -> None:
        producer, worker = cluster
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.05)  # the run has claimed the thread
            await QueuePublisherSink(producer).submit(_request("now"))
            await asyncio.sleep(0.1)
            assert [w["event"]["text"] for w in handled] == ["now"]

        await relay.drain()
        assert not relay.pending
        # The claim is gone: the next message is a stream entry for whichever worker is free.
        assert not await producer.steer_push(THREAD, {"text": "late"})

    async def test_a_message_that_lands_as_the_run_ends_is_handed_back_not_lost(self, cluster: Any) -> None:
        producer, worker = cluster
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        relay._poll_seconds = 60  # the poller never gets to it before the run ends
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.05)
            await QueuePublisherSink(producer).submit(_request("last words"))
        await relay.drain()

        assert [w["event"]["text"] for w in handled] == ["last words"]

    async def test_a_run_takes_over_the_thread_once_a_dead_workers_claim_lapses(self, cluster: Any) -> None:
        producer, worker = cluster
        await producer.steer_claim(THREAD, "dead", 0.15)
        await producer.steer_push(THREAD, {"event": {"text": "orphan"}})
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.4)
        await relay.drain()

        assert [w["event"]["text"] for w in handled] == ["orphan"]

    async def test_a_run_that_ends_before_a_dead_workers_claim_lapses_still_runs_what_it_left(
        self, cluster: Any
    ) -> None:
        producer, worker = cluster
        await producer.steer_claim(THREAD, "dead", 0.3)
        await producer.steer_push(THREAD, {"event": {"text": "orphan"}})
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.05)  # over long before the dead claim lapses
        await relay.drain()

        assert [w["event"]["text"] for w in handled] == ["orphan"]
        assert not await producer.steer_push(THREAD, {"text": "late"})

    async def test_the_claim_is_kept_until_a_message_handed_back_has_run(self, cluster: Any) -> None:
        producer, worker = cluster
        turns: list[Any] = []

        async def handle(wire: dict[str, Any], done: Any) -> None:
            turns.append(done)  # a turn that has not finished: it may be waiting for a slot

        relay = RedisSteeringRelay(worker, handle, poll_seconds=60, claim_ttl_seconds=5, claim_retry_seconds=0.02)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.05)
            await QueuePublisherSink(producer).submit(_request("last words"))  # lands as the run ends
        await asyncio.sleep(0.3)

        assert len(turns) == 1
        assert relay.pending
        # Still this worker's thread: another worker must not take it, and replies still reach the inbox.
        assert await producer.steer_claim(THREAD, "other", 5) is False
        assert await producer.steer_push(THREAD, {"event": {"text": "again"}})

        await turns[0]()
        for _ in range(2):  # the reply that arrived meanwhile is handed back the same way
            await asyncio.sleep(0.2)
            while turns[1:]:
                await turns.pop(1)()
        await relay.drain()

        assert not await producer.steer_push(THREAD, {"text": "late"})
        assert await worker.client.llen(f"abt:steer:{{{THREAD}}}:processing") == 0

    async def test_the_claim_is_renewed_while_the_worker_is_slow_to_take_a_message(self, cluster: Any) -> None:
        producer, worker = cluster
        gate = asyncio.Event()
        taken = asyncio.Event()

        async def handle(wire: dict[str, Any], done: Any) -> None:
            taken.set()
            await gate.wait()  # every slot is busy: the hand-over waits for one
            await done()

        relay = RedisSteeringRelay(worker, handle, poll_seconds=0.01, claim_ttl_seconds=0.3, claim_retry_seconds=0.02)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.05)
            await QueuePublisherSink(producer).submit(_request("now"))
            await asyncio.wait_for(taken.wait(), 2)
            await asyncio.sleep(0.8)  # well past the claim's lifetime

            assert await producer.steer_claim(THREAD, "other", 1) is False
            gate.set()
        await relay.drain()

    async def test_a_message_that_could_not_be_cleared_is_cleared_when_redis_is_back(self, cluster: Any) -> None:
        producer, worker = cluster
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)
        real_done = worker.steer_done
        calls = 0

        async def flaky(*args: Any) -> None:
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise ConnectionError("redis blip")
            await real_done(*args)

        with patch.object(worker, "steer_done", side_effect=flaky):
            with steering_scope(THREAD):
                await asyncio.sleep(0.05)
                await QueuePublisherSink(producer).submit(_request("now"))
                await asyncio.sleep(0.1)
            await asyncio.wait_for(relay.drain(), 5)

        assert calls >= 3
        assert await worker.client.llen(f"abt:steer:{{{THREAD}}}:processing") == 0
        assert not await producer.steer_push(THREAD, {"text": "late"})  # and the claim was let go

    async def test_a_thread_another_worker_runs_is_left_alone(self, cluster: Any) -> None:
        producer, worker = cluster
        await producer.steer_claim(THREAD, "someone-else", 30)
        await producer.steer_push(THREAD, {"text": "theirs"})
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled, claim_ttl_seconds=0.3)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.1)
        await relay.drain()

        assert handled == []
        assert [w["text"] for _, w in await producer.steer_take(THREAD)] == ["theirs"]

    async def test_what_a_dead_worker_left_in_the_inbox_is_read_by_the_next_run(self, cluster: Any) -> None:
        producer, worker = cluster
        await producer.steer_claim(THREAD, "dead", 0.15)  # never released: it lapses
        await producer.steer_push(THREAD, {"event": {"text": "orphan"}})
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.4)
        await relay.drain()

        assert handled == [{"event": {"text": "orphan"}}]

    async def test_the_message_is_shown_to_the_run_through_the_workers_executor(self, cluster: Any) -> None:
        """Producer -> Redis inbox -> worker -> the agent's channel, with the worker's own submit path."""
        from pathlib import Path

        from abt.watch.dispatcher import LocalExecutor

        producer, worker = cluster
        executor = LocalExecutor(Path("/tmp"), max_concurrent=1, retry_attempts=1)
        runs: list[str] = []
        read: list[str] = []
        release = asyncio.Event()

        async def run(vars_: dict[str, str], **_k: Any) -> bool:
            runs.append(vars_["message"])
            with steering_scope(THREAD) as channel:
                assert channel is not None
                await release.wait()
                read.extend(m.text for m in channel.drain(THREAD))
            return False

        async def handle(wire: dict[str, Any], done: Any) -> None:
            await executor.submit(dataclasses.replace(DispatchRequest.from_wire(wire), on_complete=done))

        relay = RedisSteeringRelay(worker, handle, poll_seconds=0.01, claim_ttl_seconds=5)
        set_steering_relay(relay)
        with patch.object(executor, "_run_workflow", side_effect=run):
            await executor.submit(_request("start", event_type="app_mention", ts="100.0"))
            await asyncio.sleep(0.1)
            await QueuePublisherSink(producer).submit(_request("change course"))
            await asyncio.sleep(0.1)
            release.set()
            await executor.drain()
            await relay.drain()

        assert read == ["change course"]
        assert runs == ["start"]
        assert await worker.client.llen(f"abt:steer:{{{THREAD}}}:processing") == 0

    async def test_a_message_taken_by_a_worker_that_died_is_read_by_the_next_run(self, cluster: Any) -> None:
        producer, worker = cluster
        await producer.steer_claim(THREAD, "dead", 0.15)  # never released: it lapses
        await producer.steer_push(THREAD, {"event": {"text": "first"}})
        await producer.steer_push(THREAD, {"event": {"text": "second"}})
        # The dead worker took both and never reached its agent: they stay on the processing list.
        assert len(await producer.steer_take(THREAD)) == 2
        assert await producer.steer_take(THREAD) == []
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.4)
        await relay.drain()

        assert [w["event"]["text"] for w in handled] == ["first", "second"]
        assert await worker.client.llen(f"abt:steer:{{{THREAD}}}:processing") == 0

    async def test_a_message_stays_on_the_processing_list_until_it_is_done(self, cluster: Any) -> None:
        producer, worker = cluster
        await worker.steer_claim(THREAD, "w1", 30)
        await producer.steer_push(THREAD, {"text": "a"})
        [(raw, _)] = await worker.steer_take(THREAD)
        processing = f"abt:steer:{{{THREAD}}}:processing"
        assert await worker.client.llen(processing) == 1
        await worker.steer_done(THREAD, raw)
        assert await worker.client.llen(processing) == 0

    async def test_a_run_that_ends_while_a_message_is_being_handed_over_does_not_lose_it(self, cluster: Any) -> None:
        producer, worker = cluster
        handled: list[str] = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def handle(wire: dict[str, Any], done: Any) -> None:
            entered.set()
            await release.wait()
            handled.append(wire["event"]["text"])
            await done()

        relay = RedisSteeringRelay(worker, handle, poll_seconds=0.01, claim_ttl_seconds=5)
        set_steering_relay(relay)
        with steering_scope(THREAD):
            await asyncio.sleep(0.05)
            await QueuePublisherSink(producer).submit(_request("in flight"))
            await entered.wait()
        release.set()
        await relay.drain()

        assert handled == ["in flight"]

    async def test_a_run_that_ends_while_the_thread_is_being_claimed_releases_it(self, cluster: Any) -> None:
        producer, worker = cluster
        relay = self._relay(worker, [])
        set_steering_relay(relay)
        real_claim = worker.steer_claim

        async def slow_claim(*args: Any) -> bool:
            await asyncio.sleep(0.05)
            return await real_claim(*args)

        with patch.object(worker, "steer_claim", side_effect=slow_claim), steering_scope(THREAD):
            pass
        await relay.drain()

        assert not await producer.steer_push(THREAD, {"text": "late"})

    async def test_a_follow_up_run_claims_the_thread_only_after_the_previous_run_released_it(
        self, cluster: Any
    ) -> None:
        _, worker = cluster
        relay = self._relay(worker, [])
        set_steering_relay(relay)
        events: list[tuple[str, bool | None]] = []
        real_claim, real_release, real_take = worker.steer_claim, worker.steer_release, worker.steer_take

        async def claim(*args: Any) -> bool:
            won = await real_claim(*args)
            events.append(("claim", won))
            return won

        async def release(*args: Any) -> bool:
            released = await real_release(*args)
            events.append(("release", None) if released else ("kept", None))
            return released

        async def take(*args: Any) -> Any:
            await asyncio.sleep(0.1)  # the leftovers are still being read when the follow-up run starts
            events.append(("take", None))
            return await real_take(*args)

        with (
            patch.object(worker, "steer_claim", side_effect=claim),
            patch.object(worker, "steer_release", side_effect=release),
            patch.object(worker, "steer_take", side_effect=take),
        ):
            with steering_scope(THREAD):
                await asyncio.sleep(0.05)
            with steering_scope(THREAD):
                await asyncio.sleep(0.4)
            await relay.drain()

        released = events.index(("release", None))
        claims = [i for i, e in enumerate(events) if e == ("claim", True)]
        assert claims[0] < released < claims[1]
        assert ("take", None) in events[:released]  # what was left is read while the claim is still held

    async def test_a_release_that_fails_is_asked_again(self, cluster: Any) -> None:
        producer, worker = cluster
        relay = self._relay(worker, [])
        set_steering_relay(relay)
        real_release = worker.steer_release
        attempts = 0

        async def flaky(*args: Any) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("redis blip")
            return await real_release(*args)

        with patch.object(worker, "steer_release", side_effect=flaky):
            with steering_scope(THREAD):
                await asyncio.sleep(0.05)
            await relay.drain()

        assert attempts == 2
        assert not await producer.steer_push(THREAD, {"text": "late"})

    async def test_a_claim_that_fails_is_asked_again(self, cluster: Any) -> None:
        producer, worker = cluster
        relay = self._relay(worker, [])
        set_steering_relay(relay)
        real_claim = worker.steer_claim
        attempts = 0

        async def flaky(*args: Any) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("redis blip")
            return await real_claim(*args)

        with patch.object(worker, "steer_claim", side_effect=flaky), steering_scope(THREAD):
            await asyncio.sleep(0.2)
            assert await producer.steer_push(THREAD, {"event": {"text": "hello"}})
        await relay.drain()

        assert attempts >= 2

    async def test_a_message_left_listed_by_a_failed_read_is_run_when_the_run_ends(self, cluster: Any) -> None:
        producer, worker = cluster
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled)
        set_steering_relay(relay)

        with steering_scope(THREAD):
            await asyncio.sleep(0.05)
            await producer.steer_push(THREAD, {"event": {"text": "orphan"}})
            # Moved to the processing list, handler never saw it: the state a read that died part way leaves.
            await worker.client.lmove(
                f"abt:steer:{{{THREAD}}}:inbox", f"abt:steer:{{{THREAD}}}:processing", "LEFT", "RIGHT"
            )
        await relay.drain()

        assert [w["event"]["text"] for w in handled] == ["orphan"]
        assert not await producer.steer_push(THREAD, {"text": "late"})

    async def test_a_worker_that_cannot_renew_past_the_ttl_leaves_the_threads_inbox_alone(self, cluster: Any) -> None:
        producer, worker = cluster
        handled: list[dict[str, Any]] = []
        relay = self._relay(worker, handled, claim_ttl_seconds=0.3)
        set_steering_relay(relay)

        async def down(*args: Any) -> bool:
            raise ConnectionError("redis outage")

        with patch.object(worker, "steer_renew", side_effect=down), steering_scope(THREAD):
            await asyncio.sleep(0.5)  # past the TTL: the claim lapsed, and another worker takes the thread
            assert await producer.steer_claim(THREAD, "w2", 30)
            assert await producer.steer_push(THREAD, {"event": {"text": "theirs"}})
        await relay.drain()

        assert handled == []
        assert [w["event"]["text"] for _, w in await producer.steer_take(THREAD)] == ["theirs"]
