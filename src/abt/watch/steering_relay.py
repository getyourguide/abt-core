"""Carry steering messages across ``abt watch produce`` and ``consume``.

The producer that receives a chat message cannot reach the agent: the run is in a worker. A worker that runs
a thread claims it in Redis for as long as the run lasts and empties an inbox for it, and the producer puts
a message for a claimed thread in that inbox instead of the stream (``QueuePublisherSink``). Each message
then takes the path a stream entry takes (``handle``), where the worker's own executor hands it to the run.

A message stays in Redis, on a processing list, until the agent has read it or it has run as a turn. A claim that
lapses (the worker died) leaves both lists behind; the next worker to claim the thread runs what they hold.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from abt.log import get_logger

if TYPE_CHECKING:
    from abt.watch.queue import RedisQueue

logger = get_logger(__name__)

POLL_SECONDS = 0.5
#: The claim lapses this long after the last renewal, so a worker that dies stops receiving within it.
CLAIM_TTL_SECONDS = 30.0
#: A run whose thread another holder still claims asks again this often, so it takes over once that claim
#: lapses (a worker that died mid-run, whose job another worker was given).
CLAIM_RETRY_SECONDS = 2.0
RELEASE_ATTEMPTS = 4
MAX_RETRY_SECONDS = 5.0


@dataclass
class _Run:
    thread_id: str
    claimed: bool = False
    #: When the claim was last known to be held; a Redis outage longer than the TTL means another worker may hold it.
    held_at: float = 0.0
    poller: asyncio.Task[None] | None = None
    #: Renews the claim from the moment it is held until the thread is handed back.
    renewer: asyncio.Task[None] | None = None
    #: Set when the run ended. The poller stops at its next turn instead of being cancelled, because a
    #: cancel can land between taking a message and handing it over.
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    #: The previous run of this thread winding down; its claim is the same key this run needs.
    after: asyncio.Task[None] | None = None


class RedisSteeringRelay:
    """Implements :class:`abt.contracts.steering.SteeringRelay` on a :class:`~abt.watch.queue.RedisQueue`."""

    def __init__(
        self,
        queue: RedisQueue,
        handle: Callable[[dict[str, Any], Callable[[], Awaitable[None]]], Awaitable[None]],
        *,
        poll_seconds: float = POLL_SECONDS,
        claim_ttl_seconds: float = CLAIM_TTL_SECONDS,
        claim_retry_seconds: float = CLAIM_RETRY_SECONDS,
    ) -> None:
        self._queue = queue
        self._handle = handle
        self._poll_seconds = poll_seconds
        self._claim_ttl = claim_ttl_seconds
        self._claim_retry = claim_retry_seconds
        self._holder = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._tasks: set[asyncio.Task[None]] = set()
        #: The task handing back the last run of a thread: a follow-up run claims only after it has released.
        self._finishing: dict[str, asyncio.Task[None]] = {}

    def open(self, thread_id: str) -> Callable[[], None]:
        loop = asyncio.get_running_loop()
        run = _Run(thread_id)
        run.after = self._finishing.get(thread_id)
        # An empty context: what the poller starts must not inherit the run's own scope, or a message that
        # arrives after the run has ended would be dispatched as if nested in it.
        run.poller = loop.create_task(self._poll(run), context=contextvars.Context())
        self._track(run.poller)

        def closed() -> None:
            finishing = loop.create_task(self._finish(run), context=contextvars.Context())
            self._finishing[thread_id] = finishing
            finishing.add_done_callback(
                lambda t: self._finishing.get(thread_id) is t and self._finishing.pop(thread_id)
            )
            self._track(finishing)

        return closed

    @property
    def pending(self) -> bool:
        """Whether a run is still being served or handing back its leftovers."""
        return bool(self._tasks)

    async def drain(self) -> None:
        """Wait for the runs that ended to hand back their leftovers."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _track(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver(self, thread_id: str) -> list[asyncio.Future[None]]:
        """Hand the inbox to the worker; one future per message, done once an agent read it or it ran as a turn."""
        loop = asyncio.get_running_loop()
        settled: list[asyncio.Future[None]] = []
        for raw, wire in await self._queue.steer_take(thread_id):
            future: asyncio.Future[None] = loop.create_future()
            settled.append(future)
            done = partial(self._settle, thread_id, raw, future)
            try:
                await self._handle(wire, done)
            except Exception:
                logger.warning("Steering relay: could not hand a message to the worker", exc_info=True)
                await done()
        return settled

    async def _settle(self, thread_id: str, raw: str, future: asyncio.Future[None]) -> None:
        """The message was read or ran as a turn: take it off the processing list, then let the hand-back go on."""
        try:
            await self._queue.steer_done(thread_id, raw)
        except Exception:
            logger.warning("Steering relay: could not clear a message of thread %s, retrying", thread_id, exc_info=True)
            # Off the caller's path (a finished turn must not wait on Redis), and the hand-back keeps waiting
            # for the future: letting it go with the message still listed would hold the claim forever.
            self._track(asyncio.get_running_loop().create_task(self._clear(thread_id, raw, future)))
            return
        if not future.done():
            future.set_result(None)

    async def _clear(self, thread_id: str, raw: str, future: asyncio.Future[None]) -> None:
        delay = self._poll_seconds
        while True:
            await asyncio.sleep(delay)
            try:
                await self._queue.steer_done(thread_id, raw)
                break
            except Exception:
                logger.warning("Steering relay: clearing a message of thread %s failed again", thread_id, exc_info=True)
                delay = min(delay * 2, MAX_RETRY_SECONDS)
        if not future.done():
            future.set_result(None)

    async def _stopped_within(self, run: _Run, seconds: float) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(run.stop.wait(), seconds)
        return run.stop.is_set()

    async def _claim(self, run: _Run) -> bool:
        """Claim the thread, asking again while another holder has it; ``False`` if the run ended first."""
        while not run.claimed:
            try:
                await self._acquire(run)
            except Exception:
                logger.warning("Steering relay: could not claim thread %s, retrying", run.thread_id, exc_info=True)
            if not run.claimed and await self._stopped_within(run, self._claim_retry):
                return False
        return True

    async def _acquire(self, run: _Run) -> bool:
        run.claimed = await self._queue.steer_claim(run.thread_id, self._holder, self._claim_ttl)
        if run.claimed:
            run.held_at = time.monotonic()
        return run.claimed

    async def _recover(self, run: _Run) -> None:
        """Put what was taken but never finished back in the inbox: nothing alive is handling it."""
        moved = await self._queue.steer_requeue(run.thread_id)
        if moved:
            logger.info("Steering relay: recovered %d message(s) left on thread %s", moved, run.thread_id)

    async def _keep_claim(self, run: _Run) -> bool:
        if await self._queue.steer_renew(run.thread_id, self._holder, self._claim_ttl):
            run.held_at = time.monotonic()
            return True
        return await self._acquire(run)

    async def _renew(self, run: _Run) -> None:
        """Keep the claim for as long as the thread is served, whatever the handler is waiting for.

        Handing a message to the worker can wait for a free slot for as long as other work takes, so renewing
        from the loop that delivers would let the claim lapse in the middle of it.
        """
        while run.claimed:
            await asyncio.sleep(self._claim_ttl / 3)
            try:
                await self._keep_claim(run)
            except Exception:
                logger.warning(
                    "Steering relay: could not renew the claim on %s, retrying", run.thread_id, exc_info=True
                )
                if time.monotonic() - run.held_at >= self._claim_ttl:
                    # Unknown after a full TTL: another worker may hold it now, and taking its inbox would steal it.
                    logger.warning("Steering relay: giving up the claim on %s, it may have lapsed", run.thread_id)
                    run.claimed = False

    def _start_renewing(self, run: _Run) -> None:
        run.renewer = asyncio.get_running_loop().create_task(self._renew(run), context=contextvars.Context())

    async def _poll(self, run: _Run) -> None:
        try:
            if run.after is not None:
                await asyncio.wait({run.after})
            if not await self._claim(run):
                return
            self._start_renewing(run)
            recovered = False
            while run.claimed:
                try:
                    if not recovered:
                        # What a worker that died mid-run left behind is this run's to read.
                        await self._recover(run)
                        recovered = True
                    await self._deliver(run.thread_id)
                except Exception:
                    logger.warning("Steering relay: Redis unavailable, retrying", exc_info=True)
                if await self._stopped_within(run, self._poll_seconds):
                    break
        except Exception:
            logger.warning("Steering relay: stopped for thread %s", run.thread_id, exc_info=True)

    async def _adopt(self, run: _Run) -> bool:
        """Claim the thread of a run that ended while another holder still had it.

        That holder may be a worker that died: its messages are nobody's until its claim lapses, which
        can be after this run ended. Waiting one claim lifetime tells a dead holder from a live one,
        who keeps renewing and is left alone.
        """
        deadline = time.monotonic() + self._claim_ttl + self._claim_retry
        while not run.claimed and time.monotonic() < deadline:
            await self._acquire(run)
            if not run.claimed:
                await asyncio.sleep(self._claim_retry)
        if run.claimed:
            self._start_renewing(run)
            await self._recover(run)
        return run.claimed

    async def _finish(self, run: _Run) -> None:
        run.stop.set()
        if run.poller is not None:
            await run.poller
        try:
            if not run.claimed and not await self._adopt(run):
                return
            await self._hand_back(run)
        except Exception:
            logger.warning(
                "Steering relay: could not hand back the leftovers of thread %s", run.thread_id, exc_info=True
            )
        finally:
            if run.renewer is not None:
                run.renewer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await run.renewer

    async def _hand_back(self, run: _Run) -> None:
        """Run what is left in the inbox, and keep the claim until every message has settled.

        A message the run did not read becomes a turn of its own on this worker, which can wait for a slot for
        as long as other work takes. Letting the claim go before it has run would let another worker take over the
        thread's messages meanwhile, and a crash in that time would leave the message with nobody to recover it.
        """
        waiting: list[asyncio.Future[None]] = []
        while run.claimed:  # lapsed: the next run on the thread recovers what is left
            waiting = [f for f in [*waiting, *await self._deliver(run.thread_id)] if not f.done()]
            if not waiting:
                if await self._release(run):
                    return
                # Nothing of ours is in flight, yet something is still listed: a read that failed part way left
                # it with nobody. Back to the inbox, so the next pass hands it over.
                await self._recover(run)
            if waiting:
                await asyncio.wait(waiting, timeout=self._poll_seconds)
            else:
                await asyncio.sleep(self._poll_seconds)

    async def _release(self, run: _Run) -> bool:
        """Release the claim, asking again on a Redis error: a claim left up sends replies to an unread inbox."""
        for attempt in range(RELEASE_ATTEMPTS):
            try:
                return await self._queue.steer_release(run.thread_id, self._holder)
            except Exception:
                if attempt == RELEASE_ATTEMPTS - 1:
                    raise
                logger.warning("Steering relay: releasing thread %s failed, retrying", run.thread_id, exc_info=True)
                await asyncio.sleep(0.2 * 2**attempt)
        return False
