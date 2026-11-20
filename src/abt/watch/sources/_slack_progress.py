"""Slack "agent is working" indicators for a triggered turn.

Two independent, composable mechanisms, both opt-in per trigger:

- **Native thread status** (``progress: true``) — a free-text "is working…"
  line Slack renders above the composer, via the
  ``assistant.threads.setStatus`` Web API method. Deliberately *not* the newer
  ``agents.sessions.setStatus``: the newer method requires the Slack app to
  have the "Agents" feature toggled on in api.slack.com (confirmed
  empirically against the abt-core Slack app — it fails with
  ``not_authorized`` without that toggle), while ``assistant.threads.setStatus`` works
  today with the ``chat:write`` scope every abt-core Slack app already needs
  for exposures. Slack's 2026-03-05 scope update keeps ``chat:write`` support
  for this method (see
  docs.slack.dev/changelog/2026/03/05/set-status-scope-update), and unlike
  the new method's fixed status enum, this one accepts free text.
- **Reaction** (``progress_reaction: <emoji-name>``) — adds the given emoji
  to the triggering message, removed once the turn finishes. Needs
  ``reactions:write``, which native status does not.

Both attach to different targets on purpose: status goes on the *thread*
(``thread_ts`` — the parent message, same as the reply's own ts for a
top-level trigger), reaction goes on the specific *message* that fired the
trigger (``event_id`` — a thread reply's own ts, not its parent's).

Every Slack call is fire-and-forget (``asyncio.create_task``, never awaited by
the caller of :func:`start_slack_progress`) so a live trigger's dispatch loop
never waits on a Slack API round trip — the same reason ai-agentic-bot's own
``startProgressUx`` fires its initial status/reaction calls without awaiting
them. A clearing call awaits its own start task first (not the whole dispatch,
just the one Slack call) so out-of-order delivery can't land a "clear" before
the "set" it's supposed to undo.

Under ``abt watch produce`` the clear happens in another process, which cannot await
that start task. The producer instead awaits ``ProgressHandle.settled()`` before it
publishes, so the set has landed before any worker can clear it. If Slack is slower
than the bound, the request ships no indicator and the producer clears the late set
itself.

A thread status belongs to the thread, not to a message, and Slack also drops it as soon as
the bot replies in the thread. Two overlapping messages in one thread would therefore lose
the second one's status when the first finishes. Each status set registers its message on the
thread (:class:`StatusRefs`); whoever finishes while other messages are registered puts the
status back instead of clearing it, and only the last one clears. Registering by message, not
by count, makes a release idempotent (a redelivered request) and unable to consume another
message's hold (a request whose registration failed).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Protocol

from abt.log import get_logger

logger = get_logger(__name__)

DEFAULT_PROGRESS_TEXT = "is working on it…"

#: Names of the two indicators, as reported by :meth:`ProgressHandle.settled`.
STATUS_INDICATOR = "status"
REACTION_INDICATOR = "reaction"

#: Upper bound on :meth:`ProgressHandle.settled`, so a hung Slack call can delay a
#: publish by this much and no more.
_SETTLE_TIMEOUT_SECONDS = 3.0


class ProgressHandle(Protocol):
    """Returned by :func:`start_slack_progress`; clears every started indicator once awaited."""

    async def finish(self) -> None: ...

    async def settled(self) -> frozenset[str]:
        """Wait (bounded) for the "set" calls; return the indicators confirmed set.

        Empty when none landed, or when a call is still pending after the bound — in that
        case the handle clears it itself once it lands, so the caller must not rely on it.
        """
        ...


class _NullProgressHandle:
    """No-op handle: neither indicator was enabled for this event."""

    async def finish(self) -> None:
        return None

    async def settled(self) -> frozenset[str]:
        return frozenset()


NULL_PROGRESS_HANDLE: ProgressHandle = _NullProgressHandle()


class StatusRefs(Protocol):
    """Tracks which messages hold one thread status, across processes if need be."""

    async def hold_status(self, key: str, member: str) -> None: ...

    async def release_status(self, key: str, member: str) -> int:
        """Drop *member*'s hold, if it has one; return how many other members still hold *key*."""
        ...


class InProcessStatusRefs:
    """:class:`StatusRefs` for ``abt watch run``, where every request runs in this process."""

    def __init__(self) -> None:
        self._members: dict[str, set[str]] = {}

    async def hold_status(self, key: str, member: str) -> None:
        self._members.setdefault(key, set()).add(member)

    async def release_status(self, key: str, member: str) -> int:
        members = self._members.get(key, set())
        members.discard(member)
        if not members:
            self._members.pop(key, None)
        return len(members)


def _status_key(channel_id: str, thread_ts: str) -> str:
    return f"{channel_id}:{thread_ts}"


def _hold_member(owner: str, message_ts: str | None, thread_ts: str) -> str:
    """Identity of one request's hold. Two workflows can handle the same message, so the message
    alone would let them share a member and the first to finish would release both."""
    return f"{owner}:{message_ts or thread_ts}"


#: Cap on Slack calls in flight. Each lives at most the client's request timeout, so this only
#: bites when Slack is down and events keep arriving: the indicator is cosmetic, so it is skipped
#: rather than letting tasks pile up without bound.
_MAX_PENDING_CALLS = 256

_PENDING: set[asyncio.Task[bool]] = set()


async def _set_thread_status(client: Any, channel_id: str, thread_ts: str, status: str) -> None:
    await client.api_call(
        "assistant.threads.setStatus",
        json={"channel_id": channel_id, "thread_ts": thread_ts, "status": status},
    )


async def _clear_thread_status(client: Any, channel_id: str, thread_ts: str) -> None:
    await _set_thread_status(client, channel_id, thread_ts, "")


async def _end_status(
    client: Any,
    refs: StatusRefs | None,
    channel_id: str,
    thread_ts: str,
    member: str,
    still_working_text: str | None,
) -> None:
    """Finish one message's hold on the thread status: clear it if this was the last, else restore it."""
    others = 0
    if refs is not None:
        try:
            others = await refs.release_status(_status_key(channel_id, thread_ts), member)
        except Exception:
            # Falls back to clearing, as before the hold existed.
            logger.debug("Slack progress: could not release the thread status hold (cosmetic)", exc_info=True)
    if others > 0:
        if still_working_text:
            # Slack drops the status when the bot replies, so a request that is still running has lost it.
            await _set_thread_status(client, channel_id, thread_ts, still_working_text)
        return
    await _clear_thread_status(client, channel_id, thread_ts)
    if refs is None or not still_working_text:
        return
    # A message that started while the clear was in flight had its status wiped by it. It registered
    # before setting its own status, so it is visible now; releasing again is a no-op that reports
    # who is left.
    try:
        late = await refs.release_status(_status_key(channel_id, thread_ts), member)
    except Exception:
        return
    if late > 0:
        await _set_thread_status(client, channel_id, thread_ts, still_working_text)


async def _remove_reaction_call(client: Any, channel_id: str, message_ts: str, reaction: str) -> None:
    await client.reactions_remove(channel=channel_id, timestamp=message_ts, name=reaction)


def _fire_and_forget(coro: Any, *, label: str) -> asyncio.Task[bool]:
    """Schedule `coro` without awaiting it; resolves to whether it succeeded.

    Cosmetic Slack side effects must never propagate an exception into the
    caller's event-streaming loop, and must never make that loop wait on a
    network round trip either — hence a task, not a plain `await`. The bool
    result lets a later `finish()` skip a clearing call for an indicator that
    never actually started (e.g. a missing `reactions:write` scope), same as
    ai-agentic-bot's own `startProgressUx` skips `reactions.remove` when its
    `reactions.add` promise resolved false.
    """

    async def _run() -> bool:
        try:
            await coro
        except Exception:
            logger.debug("Slack progress: %s failed (cosmetic)", label, exc_info=True)
            return False
        return True

    task = asyncio.create_task(_run())
    # The loop only keeps a weak reference to a task. Under `abt watch run` the
    # clearing closure holds it; under `abt watch produce` the handle is dropped as
    # soon as the request is published, so without this the set could be collected
    # mid-flight.
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)
    return task


class _CompositeProgressHandle:
    """Clears every started indicator, independently and fail-open."""

    def __init__(self, finishers: list[Any], start_tasks: dict[str, asyncio.Task[bool]]) -> None:
        self._finishers = finishers
        self._start_tasks = start_tasks
        self._finished = False

    async def settled(self) -> frozenset[str]:
        # asyncio.wait neither raises for the tasks it waits on nor cancels them on timeout.
        _, pending = await asyncio.wait(self._start_tasks.values(), timeout=_SETTLE_TIMEOUT_SECONDS)
        if pending:
            # The caller is about to hand the request to a worker that can finish before
            # this set lands, and its clear would then come first. Don't ship the indicator;
            # clear it here once it has landed (finish() awaits each set before clearing).
            _fire_and_forget(self.finish(), label="clearing a late indicator")
            return frozenset()
        return frozenset(name for name, task in self._start_tasks.items() if not task.cancelled() and task.result())

    async def finish(self) -> None:
        # One-shot: settled() clears a late set in the background, and a publish that then
        # fails clears again. A second clear would only burn rate limit, or remove a reaction
        # another workflow re-added in between.
        if self._finished:
            return
        self._finished = True
        for finisher in self._finishers:
            # Fail-open per indicator: a stuck reaction must not prevent clearing
            # the thread status (or vice versa) — each is cosmetic on its own.
            try:
                await finisher()
            except Exception:
                logger.debug("Slack progress: clearing an indicator failed (cosmetic)", exc_info=True)


def _start_status(
    client: Any, status_refs: StatusRefs | None, channel_id: str, thread_ts: str, member: str, status_text: str
) -> tuple[asyncio.Task[bool], Any]:
    """Schedule the thread-status set; return its task and the closure that ends this message's hold."""

    async def _hold_and_set() -> None:
        key = _status_key(channel_id, thread_ts)
        if status_refs is not None:
            # Registered before the set, so a message that finishes (or is finishing) in this thread
            # sees this one and restores its status instead of clearing it. Inside the start task so
            # settled() covers it: the hold must exist before a worker can finish and release it.
            await status_refs.hold_status(key, member)
        try:
            await _set_thread_status(client, channel_id, thread_ts, status_text)
        except Exception:
            # Reported as failed, so nothing later releases a hold whose status never landed.
            if status_refs is not None:
                with contextlib.suppress(Exception):
                    await status_refs.release_status(key, member)
            raise

    start_task = _fire_and_forget(_hold_and_set(), label="setting thread status")

    async def _clear_status() -> None:
        # Await the set before clearing (not the whole dispatch — just this one
        # Slack call) so out-of-order delivery can't land the clear first, and
        # skip the clear entirely if the set never actually landed.
        if not await start_task:
            return
        await _end_status(client, status_refs, channel_id, thread_ts, member, status_text)

    return start_task, _clear_status


def _start_reaction(client: Any, channel_id: str, message_ts: str, reaction: str) -> tuple[asyncio.Task[bool], Any]:
    """Schedule the reaction add; return its task and the closure that removes it."""
    start_task = _fire_and_forget(
        client.reactions_add(channel=channel_id, timestamp=message_ts, name=reaction),
        label="adding reaction",
    )

    async def _remove_reaction() -> None:
        # Same ordering + skip-on-failure reasoning as _clear_status above.
        if not await start_task:
            return
        await _remove_reaction_call(client, channel_id, message_ts, reaction)

    return start_task, _remove_reaction


async def start_slack_progress(
    *,
    bot_token: str,
    channel_id: str | None,
    thread_ts: str | None,
    message_ts: str | None,
    status_text: str | None = None,
    reaction: str | None = None,
    status_refs: StatusRefs | None = None,
    owner: str = "",
) -> ProgressHandle:
    """Start whichever indicators are enabled (``status_text``, ``reaction``, both, or neither).

    Returns as soon as the Slack calls are scheduled, not once they complete —
    see the module docstring; a caller that needs them landed (the producer, before
    it publishes a request a worker may finish instantly) awaits ``settled()``.
    A missing ``channel_id`` or missing target ts skips the corresponding indicator
    entirely; a Slack call that eventually fails (bad scope, invalid emoji, network
    error) is swallowed at the task level and never surfaces here or in the
    returned handle's `finish()`.
    """
    if not channel_id or not (status_text or reaction):
        return NULL_PROGRESS_HANDLE
    # An indicator is up to two calls (status + reaction), so leave room for both.
    if len(_PENDING) + 2 > _MAX_PENDING_CALLS:
        logger.debug("Slack progress: %d calls already in flight, skipping this indicator", len(_PENDING))
        return NULL_PROGRESS_HANDLE

    from slack_sdk.web.async_client import AsyncWebClient

    client = AsyncWebClient(token=bot_token)
    finishers: list[Any] = []
    start_tasks: dict[str, asyncio.Task[bool]] = {}

    if status_text and thread_ts:
        start_tasks[STATUS_INDICATOR], finisher = _start_status(
            client, status_refs, channel_id, thread_ts, _hold_member(owner, message_ts, thread_ts), status_text
        )
        finishers.append(finisher)
    if reaction and message_ts:
        start_tasks[REACTION_INDICATOR], finisher = _start_reaction(client, channel_id, message_ts, reaction)
        finishers.append(finisher)

    if not finishers:
        return NULL_PROGRESS_HANDLE
    return _CompositeProgressHandle(finishers, start_tasks)


async def clear_slack_progress(
    *,
    bot_token: str,
    channel_id: str | None,
    thread_ts: str | None,
    message_ts: str | None,
    status: bool,
    reaction: str | None,
    status_text: str | None = None,
    status_refs: StatusRefs | None = None,
    owner: str = "",
) -> None:
    """Clear indicators that another process started, from plain data.

    The distributed counterpart of the handle :func:`start_slack_progress` returns:
    ``abt watch produce`` sets the indicators, and the ``consume`` process that runs
    the workflow clears them. Unlike the handle's closures there is no start task to
    await — the producer confirmed the set (``ProgressHandle.settled()``) before it
    published the request. Each indicator is cleared independently and fail-open,
    like :class:`_CompositeProgressHandle`; a missing ``slack_sdk`` raises to the
    dispatcher's own ``on_complete`` guard, which logs it.
    """
    if not channel_id:
        return

    clears: list[tuple[str, Any]] = []
    if status and thread_ts:
        clears.append(
            (
                "thread status",
                lambda client: _end_status(
                    client, status_refs, channel_id, thread_ts, _hold_member(owner, message_ts, thread_ts), status_text
                ),
            )
        )
    if reaction and message_ts:
        clears.append(("reaction", lambda client: _remove_reaction_call(client, channel_id, message_ts, reaction)))
    if not clears:
        return

    from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
    from slack_sdk.web.async_client import AsyncWebClient

    # Reactions are rate-limited per method; a burst of finished requests would otherwise
    # leave the ones that hit the limit with a stuck indicator. One retry honours Retry-After.
    client = AsyncWebClient(token=bot_token, retry_handlers=[AsyncRateLimitErrorRetryHandler(max_retry_count=1)])
    for label, clear in clears:
        try:
            await clear(client)
        except Exception:
            logger.debug("Slack progress: clearing the %s failed (cosmetic)", label, exc_info=True)
