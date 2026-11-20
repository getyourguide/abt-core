"""Unit tests for AsyncQueueConfirmationGate."""

from __future__ import annotations

import asyncio

import pytest

from abt.contracts.confirmation import ConfirmationDecision, ConfirmationRequest
from abt.serve.confirmation_gate import AsyncQueueConfirmationGate


def _req(request_id: str = "req1", tool_name: str = "my_tool") -> ConfirmationRequest:
    return ConfirmationRequest(request_id=request_id, agent_name="bot", tool_name=tool_name)


class _MockSink:
    def __init__(self) -> None:
        self.confirmation_requests: list[ConfirmationRequest] = []
        self.confirmation_resolved: list[tuple[str, bool]] = []

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        self.confirmation_requests.append(req)

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        self.confirmation_resolved.append((request_id, approved))


@pytest.mark.asyncio
async def test_request_suspends_until_resolve_approve() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req()

    async def _resolver() -> None:
        await asyncio.sleep(0)  # yield to let request() start
        gate.resolve(req.request_id, approved=True)

    decision, _ = await asyncio.gather(gate.request(req), _resolver())
    assert decision.approved is True


@pytest.mark.asyncio
async def test_request_suspends_until_resolve_deny() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req("r2")

    async def _resolver() -> None:
        await asyncio.sleep(0)
        gate.resolve(req.request_id, approved=False)

    decision, _ = await asyncio.gather(gate.request(req), _resolver())
    assert decision.approved is False


@pytest.mark.asyncio
async def test_sink_receives_confirmation_request_event() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req("r3", tool_name="delete_all")

    async def _resolver() -> None:
        await asyncio.sleep(0)
        gate.resolve(req.request_id, approved=True)

    await asyncio.gather(gate.request(req), _resolver())
    assert len(sink.confirmation_requests) == 1
    assert sink.confirmation_requests[0].tool_name == "delete_all"


@pytest.mark.asyncio
async def test_sink_receives_confirmation_resolved_event() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req("r4")

    async def _resolver() -> None:
        await asyncio.sleep(0)
        gate.resolve(req.request_id, approved=False)

    await asyncio.gather(gate.request(req), _resolver())
    assert sink.confirmation_resolved == [("r4", False)]


def test_resolve_unknown_request_id_returns_false() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    assert gate.resolve("nonexistent", approved=True) is False


@pytest.mark.asyncio
async def test_resolve_twice_is_idempotent() -> None:
    """Second resolve call returns False (future already done)."""
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req("r5")

    async def _double_resolve() -> None:
        await asyncio.sleep(0)
        first = gate.resolve(req.request_id, approved=True)
        second = gate.resolve(req.request_id, approved=False)
        assert first is True
        assert second is False

    await asyncio.gather(gate.request(req), _double_resolve())


@pytest.mark.asyncio
async def test_pending_cleaned_up_after_resolve() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req("r6")

    async def _resolver() -> None:
        await asyncio.sleep(0)
        gate.resolve(req.request_id, approved=True)

    await asyncio.gather(gate.request(req), _resolver())
    assert req.request_id not in gate._pending


@pytest.mark.asyncio
async def test_pending_cleaned_up_on_cancellation() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req = _req("r7")

    task = asyncio.create_task(gate.request(req))
    await asyncio.sleep(0)  # let task start and register future
    assert req.request_id in gate._pending
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert req.request_id not in gate._pending


@pytest.mark.asyncio
async def test_notify_resolved_calls_sink_without_resolving_future() -> None:
    """notify_resolved is used by middleware after timeout to update the sink."""
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    gate.notify_resolved("some-id", approved=False)
    assert sink.confirmation_resolved == [("some-id", False)]
    # The gate's pending dict is unaffected (no future was registered)
    assert "some-id" not in gate._pending


@pytest.mark.asyncio
async def test_multiple_concurrent_requests_resolved_independently() -> None:
    sink = _MockSink()
    gate = AsyncQueueConfirmationGate(sink)
    req_a = _req("a", "tool_a")
    req_b = _req("b", "tool_b")

    async def _request_a() -> ConfirmationDecision:
        return await gate.request(req_a)

    async def _request_b() -> ConfirmationDecision:
        return await gate.request(req_b)

    async def _resolver() -> None:
        await asyncio.sleep(0)
        gate.resolve("a", approved=True)
        gate.resolve("b", approved=False)

    dec_a, dec_b, _ = await asyncio.gather(_request_a(), _request_b(), _resolver())
    assert dec_a.approved is True
    assert dec_b.approved is False
