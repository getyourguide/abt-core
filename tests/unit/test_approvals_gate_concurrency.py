"""Regression test: ApprovalStore calls must not block the event loop.

``ExternalApprovalGate.post_batch`` calls a synchronous ``ApprovalStore``
(real backends like DynamoDB/SQLite do blocking network/disk I/O). If those
calls aren't offloaded via ``asyncio.to_thread``, one slow approval blocks
every other concurrently-running coroutine on the same event loop — this is
the bug fixed in gate.py/resume/orchestrator.py/resume/finalize.py.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from abt.infra.approvals.gate import ExternalApprovalGate, PendingBatch, PendingMember
from abt.infra.approvals.models import EmptyConfig, EmptyOptions
from abt.infra.approvals.store import InMemoryApprovalStore

_SLOW_SECONDS = 0.2


class _SlowStore(InMemoryApprovalStore):
    """Wraps every ``get()`` with a blocking (synchronous) sleep.

    Simulates a real network-backed store (DynamoDB) that does blocking I/O
    on whatever thread calls it — the exact shape of the bug this test guards.
    """

    def get(self, approval_id: str) -> Any:
        time.sleep(_SLOW_SECONDS)
        return super().get(approval_id)


class _RecordingExternalApproval:
    async def preflight(self, req: Any, approval_id: str, *, config: Any, options: Any) -> None:
        return None

    async def request_prompt(self, req: Any, approval_id: str, *, config: Any, options: Any) -> dict:
        return {"channel": "C1", "ts": "1.0"}


def _build_gate(store: Any, *, thread_id: str = "thr_concurrency") -> ExternalApprovalGate:
    return ExternalApprovalGate(
        store=store,
        external_approval=_RecordingExternalApproval(),
        config=EmptyConfig(),
        options=EmptyOptions(),
        thread_id=thread_id,
        workflow_name="wf_x",
        resource_name="slack_default",
        resource_type="slack",
    )


def _one_member_batch(name: str) -> PendingBatch:
    return PendingBatch(
        interrupt_id="int_1",
        members=(PendingMember(tool_call_id="tc_1", tool_name=name, tool_args={}, description=""),),
    )


async def _tick_counter(counter: list[int], stop: asyncio.Event) -> None:
    """Increments as fast as possible; a blocked event loop starves this."""
    while not stop.is_set():
        counter[0] += 1
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_approval_store_calls_do_not_block_event_loop() -> None:
    gate = _build_gate(_SlowStore())
    counter = [0]
    stop = asyncio.Event()
    ticker = asyncio.create_task(_tick_counter(counter, stop))

    ok = await gate.post_batch(_one_member_batch("deploy"))

    stop.set()
    await ticker

    assert ok is True
    # post_batch hits _SlowStore.get() at least once (idempotent-create
    # check), so a blocked loop would starve the ticker for ~_SLOW_SECONDS.
    # A healthy loop ticks tens of thousands of times in that window; a few
    # hundred is already conclusive proof it wasn't stalled.
    assert counter[0] > 100, f"event loop starved — only {counter[0]} ticks during blocking store calls"


@pytest.mark.asyncio
async def test_concurrent_gate_requests_do_not_serialize_on_slow_store() -> None:
    """N concurrent ``post_batch`` calls against a slow store finish in ~1x
    the per-call latency, not N x — proving they interleave instead of
    blocking each other on the shared event loop."""
    n = 5
    gates = [_build_gate(_SlowStore(), thread_id=f"thr_{i}") for i in range(n)]

    async def _one(i: int) -> bool:
        return await gates[i].post_batch(_one_member_batch(f"deploy_{i}"))

    start = time.monotonic()
    results = await asyncio.gather(*(_one(i) for i in range(n)))
    elapsed = time.monotonic() - start

    assert all(results)
    # Serialized (blocking) execution would take n * _SLOW_SECONDS+; a
    # generous 3x-single-call budget gives ample margin while still failing
    # hard if the old blocking behavior regresses.
    assert elapsed < _SLOW_SECONDS * 3, f"requests appear serialized: {elapsed:.2f}s for {n} concurrent gates"
