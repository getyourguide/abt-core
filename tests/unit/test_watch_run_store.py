"""RedisRunStore: replica-shared run state for the agent invoke API (fakeredis, no server)."""

from __future__ import annotations

import asyncio
from typing import Any

import fakeredis.aioredis as fakeredis_aioredis
import pytest

from abt.watch.run_store import (
    _TRANSITION_ATTEMPTS,
    MAX_STORED_OUTPUT_CHARS,
    Claim,
    IdempotencyConflict,
    RedisRunStore,
    is_run_id,
)


@pytest.fixture
async def client():
    c = fakeredis_aioredis.FakeRedis(decode_responses=True)
    yield c
    await c.aclose()


@pytest.fixture
def store(client) -> RedisRunStore:
    return RedisRunStore(client, ttl_seconds=100)


async def _finish(store: RedisRunStore, run_id: str, *, ok: bool = True) -> bool:
    return await store.finish(run_id, ok=ok, output="out", tokens_in=3, tokens_out=4, error=None if ok else "boom")


async def test_create_returns_a_queued_run_readable_by_id(store: RedisRunStore) -> None:
    run_id, created = await store.create("agent-a", "hello", None)

    record = await store.get(run_id)
    assert created is True
    assert record is not None
    assert (record["agent"], record["status"], record["output"]) == ("agent-a", "queued", None)


async def test_get_unknown_run_is_none(store: RedisRunStore) -> None:
    assert await store.get("nope") is None


async def test_same_key_and_input_returns_the_same_run(store: RedisRunStore) -> None:
    first, created_first = await store.create("agent-a", "hello", "k")
    second, created_second = await store.create("agent-a", "hello", "k")

    assert (created_first, created_second) == (True, False)
    assert second == first


async def test_same_key_with_a_different_input_conflicts(store: RedisRunStore) -> None:
    await store.create("agent-a", "hello", "k")

    with pytest.raises(IdempotencyConflict):
        await store.create("agent-a", "something else", "k")


async def test_the_same_key_on_another_agent_is_independent(store: RedisRunStore) -> None:
    a, _ = await store.create("agent-a", "hello", "k")
    b, created = await store.create("agent-b", "hello", "k")

    assert created is True
    assert a != b


async def test_concurrent_creates_with_one_key_yield_one_run(store: RedisRunStore) -> None:
    results = await asyncio.gather(*(store.create("agent-a", "hello", "k") for _ in range(10)))

    assert len({run_id for run_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1


async def test_idempotency_key_never_appears_in_a_redis_key_name(store: RedisRunStore, client) -> None:
    await store.create("agent-a", "hello", "../../weird key:with*glob")

    names = [k async for k in client.scan_iter("abt:runidem:*")]
    assert len(names) == 1
    assert "weird" not in names[0]


async def test_claim_moves_a_queued_run_to_running(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)

    assert await store.claim(run_id, "w1", agent="agent-a") is Claim.ACQUIRED
    assert (await store.get(run_id))["status"] == "running"


async def test_a_run_held_by_a_live_worker_cannot_be_claimed_again(store: RedisRunStore) -> None:
    """The slow-agent case: --acks-late redelivers an entry whose first worker is still running it."""
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")

    assert await store.claim(run_id, "w2", agent="agent-a") is Claim.HELD_ELSEWHERE


async def test_a_run_whose_worker_died_can_be_claimed_once_its_lease_expires(store: RedisRunStore, client) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")

    await client.delete(f"abt:runlease:{run_id}")  # what the lease TTL does after the worker stops renewing

    assert await store.claim(run_id, "w2", agent="agent-a") is Claim.ACQUIRED


async def test_a_finished_or_unknown_run_is_never_claimed(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await _finish(store, run_id)
    await store.release_lease(run_id, "w1")

    assert await store.claim(run_id, "w2", agent="agent-a") is Claim.FINISHED
    assert await store.claim("nope", "w2", agent="agent-a") is Claim.FINISHED


async def test_a_wire_naming_another_agent_cannot_claim_the_run(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)

    assert await store.claim(run_id, "w1", agent="agent-b") is Claim.FINISHED
    assert (await store.get(run_id))["status"] == "queued"


async def test_only_the_owner_renews_or_releases_a_lease(store: RedisRunStore, client) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    key = f"abt:runlease:{run_id}"

    assert await store.renew_lease(run_id, "intruder") is False
    await store.release_lease(run_id, "intruder")
    assert await client.exists(key) == 1

    await client.expire(key, 5)
    assert await store.renew_lease(run_id, "w1") is True
    assert await client.ttl(key) > 5

    await store.release_lease(run_id, "w1")
    assert await client.exists(key) == 0


async def test_the_lease_expires_by_itself(client) -> None:
    store = RedisRunStore(client, lease_ttl_seconds=7)
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")

    assert 0 < await client.ttl(f"abt:runlease:{run_id}") <= 7


async def test_a_finished_run_is_never_overwritten(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    assert await _finish(store, run_id) is True

    assert await _finish(store, run_id, ok=False) is False
    record = await store.get(run_id)
    assert (record["status"], record["output"], record["tokens_in"], record["tokens_out"]) == ("succeeded", "out", 3, 4)


async def test_a_run_id_from_a_url_cannot_reach_idempotency_or_lease_keys(store: RedisRunStore, client) -> None:
    run_id, _ = await store.create("agent-a", "hello", "k")
    await store.claim(run_id, "w1", agent="agent-a")

    names = [k async for k in client.scan_iter("abt:run:*")]

    assert names == [f"abt:run:{run_id}"]


async def test_finish_records_failure(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)

    await _finish(store, run_id, ok=False)

    record = await store.get(run_id)
    assert (record["status"], record["ok"], record["error"]) == ("failed", False, "boom")


async def test_finishing_an_unknown_run_is_false(store: RedisRunStore) -> None:
    assert await _finish(store, "nope") is False


async def test_records_expire_and_finish_refreshes_the_ttl(store: RedisRunStore, client) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    key = f"abt:run:{run_id}"
    assert 0 < await client.ttl(key) <= 100

    await client.expire(key, 5)
    await _finish(store, run_id)

    assert await client.ttl(key) > 5


async def test_a_lease_that_lapsed_during_an_outage_is_retaken_by_its_running_worker(
    store: RedisRunStore, client
) -> None:
    """Redis unreachable for longer than the lease: the agent is alive, so a redelivery must still find it held."""
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await client.delete(f"abt:runlease:{run_id}")

    assert await store.renew_lease(run_id, "w1") is True

    assert await store.claim(run_id, "w2", agent="agent-a") is Claim.HELD_ELSEWHERE


async def test_a_lapsed_lease_is_not_retaken_for_a_finished_run(store: RedisRunStore, client) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await _finish(store, run_id)
    await client.delete(f"abt:runlease:{run_id}")

    assert await store.renew_lease(run_id, "w1") is False
    assert await client.exists(f"abt:runlease:{run_id}") == 0


async def test_a_lapsed_lease_is_not_taken_back_from_the_worker_that_took_the_run_over(
    store: RedisRunStore, client
) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await client.delete(f"abt:runlease:{run_id}")
    await store.claim(run_id, "w2", agent="agent-a")

    assert await store.renew_lease(run_id, "w1") is False
    assert await client.get(f"abt:runlease:{run_id}") == "w2"


async def test_a_result_with_a_lone_surrogate_is_stored_scrubbed_not_lost(store: RedisRunStore) -> None:
    """Serialization must not raise on it: that would leave the run `running` until it expired
    (then re-run under --acks-late)."""
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")

    assert await store.finish(run_id, ok=True, output="bad \ud83d end", tokens_in=1, tokens_out=2, error=None) is True

    record = await store.get(run_id)
    assert (record["status"], record["output"]) == ("succeeded", "bad ? end")


async def test_abandon_fails_only_a_run_that_was_started_and_lost_its_worker(store: RedisRunStore) -> None:
    dead, _ = await store.create("agent-a", "dead", None)
    await store.claim(dead, "w0", agent="agent-a")
    await store.release_lease(dead, "w0")  # started, then its worker died and the lease lapsed
    live, _ = await store.create("agent-a", "live", None)
    await store.claim(live, "w1", agent="agent-a")
    waiting, _ = await store.create("agent-a", "waiting", None)

    assert await store.abandon(dead, "gave up") is True
    assert await store.abandon(live, "gave up") is False
    assert await store.abandon(waiting, "gave up") is False  # a backlog, not poison
    assert await store.abandon(dead, "again") is False  # already final
    assert (await store.get(waiting))["status"] == "queued"

    assert (await store.get(dead))["status"] == "failed"
    assert (await store.get(dead))["error"] == "gave up"
    assert (await store.get(live))["status"] == "running"


async def test_lease_held_follows_the_lease(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    assert await store.lease_held(run_id) is False

    await store.claim(run_id, "w1", agent="agent-a")
    assert await store.lease_held(run_id) is True

    await store.release_lease(run_id, "w1")
    assert await store.lease_held(run_id) is False


async def test_republishing_a_run_is_allowed_once_per_window(store: RedisRunStore) -> None:
    assert await store.claim_republish("r1", 30) is True
    assert await store.claim_republish("r1", 30) is False
    assert await store.claim_republish("r2", 30) is True


async def test_in_progress_means_waiting_or_being_executed(store: RedisRunStore) -> None:
    waiting, _ = await store.create("agent-a", "a", None)
    executing, _ = await store.create("agent-a", "b", None)
    await store.claim(executing, "w1", agent="agent-a")
    lost, _ = await store.create("agent-a", "c", None)
    await store.claim(lost, "w2", agent="agent-a")
    await store.release_lease(lost, "w2")
    done, _ = await store.create("agent-a", "d", None)
    await store.claim(done, "w3", agent="agent-a")
    await _finish(store, done)

    assert [await store.in_progress(r) for r in (waiting, executing, lost, done, "nope")] == [
        True,
        True,
        False,
        False,
        False,
    ]


async def test_an_output_past_the_cap_is_truncated_and_flagged(client) -> None:
    store = RedisRunStore(client)
    big, _ = await store.create("agent-a", "big", None)
    small, _ = await store.create("agent-a", "small", None)

    await store.finish(big, ok=True, output="x" * (MAX_STORED_OUTPUT_CHARS + 5), tokens_in=0, tokens_out=0, error=None)
    await store.finish(small, ok=True, output="x" * MAX_STORED_OUTPUT_CHARS, tokens_in=0, tokens_out=0, error=None)

    record = await store.get(big)
    assert (len(record["output"]), record["output_truncated"]) == (MAX_STORED_OUTPUT_CHARS, True)
    assert (await store.get(small))["output_truncated"] is False


async def test_a_run_keeps_the_ttl_its_creating_pod_chose_whichever_pod_updates_it(client) -> None:
    creator = RedisRunStore(client, ttl_seconds=7200)
    other_pod = RedisRunStore(client)  # default ttl
    run_id, _ = await creator.create("agent-a", "hello", "k")
    key = f"abt:run:{run_id}"
    assert 7000 < await client.ttl(key) <= 7200
    assert 7000 < await client.ttl(f"abt:runidem:agent-a:{_sha('k')}") <= 7200

    await other_pod.claim(run_id, "w1", agent="agent-a")
    await other_pod.finish(run_id, ok=True, output="x", tokens_in=0, tokens_out=0, error=None)

    assert 7000 < await client.ttl(key) <= 7200  # not reset to the other pod's default of a day


_A_RUN_ID = "7f3c9a1e5b2d4c6f8a0b1d2e3f4a5b6c"  # the shape uuid4().hex produces; fixed so test ids are stable


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (_A_RUN_ID, True),
        ("a" * 32, False),  # right shape, not a UUIDv4
        (_A_RUN_ID.upper(), False),
        (f"{_A_RUN_ID[:8]}-{_A_RUN_ID[8:12]}-{_A_RUN_ID[12:16]}-{_A_RUN_ID[16:20]}-{_A_RUN_ID[20:]}", False),
        (_A_RUN_ID + "0", False),
        ("idem:agent-a:" + "a" * 64, False),
        ("", False),
    ],
    ids=["issued", "not-v4", "uppercase", "hyphenated", "too-long", "key-lookalike", "empty"],
)
def test_only_ids_this_store_issues_are_run_ids(value: str, valid: bool) -> None:
    assert is_run_id(value) is valid


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


async def test_lookup_finds_the_run_an_idempotency_key_maps_to_without_creating_one(
    store: RedisRunStore, client
) -> None:
    run_id, _ = await store.create("agent-a", "hello", "k")

    assert await store.lookup("agent-a", "hello", "k") == run_id
    assert await store.lookup("agent-a", "hello", "other-key") is None
    assert await store.lookup("agent-a", "hello", None) is None
    assert len([k async for k in client.scan_iter("abt:run:" + "?" * 32)]) == 1  # nothing was created
    with pytest.raises(IdempotencyConflict):
        await store.lookup("agent-a", "a different input", "k")


async def test_a_run_is_unpublished_until_it_is_marked_published(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    created_at = (await store.get(run_id))["updated_at"]
    assert (await store.get(run_id))["published_at"] is None

    await store.mark_published(run_id)

    record = await store.get(run_id)
    assert record["published_at"] is not None
    assert record["updated_at"] == created_at  # bookkeeping, not a state change
    assert record["status"] == "queued"


async def test_marking_a_finished_run_published_changes_nothing(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await _finish(store, run_id)

    await store.mark_published(run_id)

    assert (await store.get(run_id))["status"] == "succeeded"


async def test_a_released_republish_claim_can_be_taken_again_at_once(store: RedisRunStore) -> None:
    assert await store.claim_republish("r1", 30) is True
    await store.release_republish("r1")

    assert await store.claim_republish("r1", 30) is True


async def test_a_state_change_that_loses_a_race_is_retried_not_reported_as_already_moved_on(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A WatchError must be retried, not read as "already moved on", or a worker skips a run nobody executed."""
    run_id, _ = await store.create("agent-a", "hello", None)
    real = store._transition_once
    outcomes: list[bool | None] = []

    async def lose_twice_then_win(*args: Any, **kwargs: Any) -> bool | None:
        outcome = None if len(outcomes) < 2 else await real(*args, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(store, "_transition_once", lose_twice_then_win)

    assert await store.claim(run_id, "w1", agent="agent-a") is Claim.ACQUIRED
    assert len(outcomes) == 3
    assert (await store.get(run_id))["status"] == "running"


async def test_a_state_change_gives_up_after_bounded_attempts(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    calls: list[int] = []

    async def always_loses(*_a: Any, **_k: Any) -> None:
        calls.append(1)

    monkeypatch.setattr(store, "_transition_once", always_loses)

    assert await _finish(store, run_id) is False
    assert len(calls) == _TRANSITION_ATTEMPTS


async def test_concurrent_writers_to_one_run_all_resolve_to_a_single_consistent_outcome(store: RedisRunStore) -> None:
    """Real contention against fakeredis: many claims and finishes at once, exactly one claim wins."""
    run_id, _ = await store.create("agent-a", "hello", None)

    claims = await asyncio.gather(*(store.claim(run_id, f"w{i}", agent="agent-a") for i in range(20)))

    assert sum(c is Claim.ACQUIRED for c in claims) == 1
    assert sum(c is Claim.HELD_ELSEWHERE for c in claims) == 19
    assert (await store.get(run_id))["status"] == "running"


# --- cancel ----------------------------------------------------------------------------------


async def test_cancelling_a_queued_run_cancels_it_and_no_worker_will_start_it(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)

    assert await store.cancel(run_id, agent="agent-a") == ("cancelled", True)

    record = await store.get(run_id)
    assert (record["status"], record["ok"], record["error"]) == ("cancelled", False, "cancelled")
    assert await store.claim(run_id, "w1", agent="agent-a") is Claim.FINISHED
    assert await store.in_progress(run_id) is False


async def test_cancelling_a_run_a_worker_holds_asks_the_worker_to_stop(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")

    assert await store.cancel(run_id, agent="agent-a") == ("running", True)

    assert (await store.get(run_id))["status"] == "running"
    assert await store.cancel_requested(run_id) is True
    assert await store.cancel(run_id, agent="agent-a") == ("running", False)  # asking twice changes nothing


async def test_a_run_nobody_asked_to_cancel_is_not_cancel_requested(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")

    assert await store.cancel_requested(run_id) is False
    assert await store.cancel_requested("0" * 32) is False


async def test_cancelling_a_running_run_whose_worker_died_cancels_it_at_once(store: RedisRunStore, client) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await client.delete(f"abt:runlease:{run_id}")

    assert await store.cancel(run_id, agent="agent-a") == ("cancelled", True)

    assert (await store.get(run_id))["status"] == "cancelled"


async def test_a_cancel_request_left_by_a_worker_that_then_died_is_settled_by_the_next_cancel(
    store: RedisRunStore, client
) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await store.cancel(run_id, agent="agent-a")
    await client.delete(f"abt:runlease:{run_id}")

    assert await store.cancel(run_id, agent="agent-a") == ("cancelled", True)


@pytest.mark.parametrize("ok", [True, False])
async def test_cancelling_a_finished_run_changes_nothing(store: RedisRunStore, ok: bool) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await _finish(store, run_id, ok=ok)
    before = await store.get(run_id)

    assert await store.cancel(run_id, agent="agent-a") == (before["status"], False)

    assert await store.get(run_id) == before


async def test_cancelling_twice_is_idempotent(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)

    await store.cancel(run_id, agent="agent-a")

    assert await store.cancel(run_id, agent="agent-a") == ("cancelled", False)


async def test_cancelling_an_unknown_run_or_another_agents_run_is_none_and_touches_nothing(
    store: RedisRunStore,
) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)

    assert await store.cancel("0" * 32, agent="agent-a") is None
    assert await store.cancel(run_id, agent="agent-b") is None

    assert (await store.get(run_id))["status"] == "queued"


async def test_a_cancelled_run_is_terminal_for_finish_abandon_and_claim(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.cancel(run_id, agent="agent-a")

    assert await _finish(store, run_id) is False
    assert await store.abandon(run_id, "gave up") is False
    assert await store.claim(run_id, "w1", agent="agent-a") is Claim.FINISHED
    assert await store.finish_cancelled(run_id) is False
    record = await store.get(run_id)
    assert (record["status"], record["output"], record["error"]) == ("cancelled", None, "cancelled")


async def test_a_worker_records_the_cancel_it_carried_out(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", None)
    await store.claim(run_id, "w1", agent="agent-a")
    await store.cancel(run_id, agent="agent-a")

    assert await store.finish_cancelled(run_id) is True

    assert (await store.get(run_id))["status"] == "cancelled"


async def test_a_cancel_that_races_a_finish_leaves_one_consistent_outcome(store: RedisRunStore) -> None:
    """Whichever lands first wins; the other is refused, so a result is never half-overwritten."""
    for _ in range(20):
        run_id, _ = await store.create("agent-a", "hello", None)
        await store.claim(run_id, "w1", agent="agent-a")

        cancel_result, finished = await asyncio.gather(store.cancel(run_id, agent="agent-a"), _finish(store, run_id))

        record = await store.get(run_id)
        assert finished is True  # the worker's lease keeps the cancel a request, never a direct cancel
        assert record["status"] == "succeeded"
        assert record["output"] == "out"
        assert cancel_result is not None


async def test_a_cancel_that_races_a_claim_never_strands_a_run(store: RedisRunStore) -> None:
    """Either the cancel lands first (the claim finds nothing to run) or the worker holds the run when it does."""
    for _ in range(20):
        run_id, _ = await store.create("agent-a", "hello", None)

        claim, cancel = await asyncio.gather(
            store.claim(run_id, "w1", agent="agent-a"), store.cancel(run_id, agent="agent-a")
        )

        status = (await store.get(run_id))["status"]
        if claim is Claim.ACQUIRED:
            assert await store.cancel_requested(run_id) is True
            assert status in {"running", "cancelled"}
        else:
            assert (claim, status, cancel) == (Claim.FINISHED, "cancelled", ("cancelled", True))


async def test_a_key_held_before_vars_existed_still_matches_its_retry(store: RedisRunStore, client) -> None:
    """A rolling deploy must not turn the retry of an in-flight run into a 422: without vars the fingerprint is
    exactly what the previous release stored."""
    from abt.watch.run_store import _IDEM_KEY_PREFIX

    run_id, _ = await store.create("agent-a", "hello", None)
    held = f"{run_id}:{_sha('agent-a' + chr(0) + 'hello')}"
    await client.set(f"{_IDEM_KEY_PREFIX}agent-a:{_sha('k')}", held)

    assert await store.lookup("agent-a", "hello", "k") == run_id
    assert await store.create("agent-a", "hello", "k") == (run_id, False)


async def test_an_input_that_looks_like_vars_does_not_collide_with_real_vars(store: RedisRunStore) -> None:
    """Input is arbitrary text and may contain NUL: it must not be able to spell out a vars suffix."""
    run_id, _ = await store.create("agent-a", 'hi\0{"x":"y"}', "k")

    with pytest.raises(IdempotencyConflict):
        await store.create("agent-a", "hi", "k", template_vars={"x": "y"})
    assert await store.create("agent-a", 'hi\0{"x":"y"}', "k") == (run_id, False)


async def test_an_idempotency_key_binds_the_vars_regardless_of_their_order(store: RedisRunStore) -> None:
    run_id, _ = await store.create("agent-a", "hello", "k", template_vars={"a": "1", "b": "2"})

    assert await store.create("agent-a", "hello", "k", template_vars={"b": "2", "a": "1"}) == (run_id, False)
    assert await store.lookup("agent-a", "hello", "k", template_vars={"b": "2", "a": "1"}) == run_id
    for other in (None, {}, {"a": "1"}, {"a": "1", "b": "3"}):
        with pytest.raises(IdempotencyConflict):
            await store.create("agent-a", "hello", "k", template_vars=other or None)
        with pytest.raises(IdempotencyConflict):
            await store.lookup("agent-a", "hello", "k", template_vars=other or None)
