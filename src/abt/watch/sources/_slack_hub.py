"""Shared in-process Slack Socket Mode hub.

Slack load-balances events across WebSocket connections opened with the same
app token — "each payload may be sent to any of the connections"
(https://docs.slack.dev/apis/events-api/using-socket-mode). So if N watch
sources each open their own socket, every event reaches only one random source
and the rest silently miss it.

This hub opens exactly one socket per ``(bot_token, app_token)`` pair and fans
each event out to every subscribed source in-process. bolt-python only fires the
first acking ``@app.event`` listener (slackapi/bolt-python#786), so sources
cannot share an ``AsyncApp`` directly — the hub owns the single listener-set and
does its own fan-out.

Uses a module-level registry + ``asyncio.Lock``: watch is a single long-lived
event loop with no turn boundaries, so a turn-scoped cache would never be reset.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from abt.log import get_logger

logger = get_logger(__name__)

# (event, event_type_hint) -> coroutine. Subscribers MUST return quickly without
# blocking on real work (enqueue and return): _fanout awaits all of them, so a slow
# subscriber backpressures the shared socket for everyone.
Subscriber = Callable[[dict, str], Awaitable[None]]


class _SlackHub:
    """One Socket Mode WebSocket per ``(bot_token, app_token)``, shared across sources."""

    def __init__(self, bot_token: str, app_token: str) -> None:
        self._bot_token = bot_token
        self._app_token = app_token
        self._subscribers: set[Subscriber] = set()
        self._handler: Any | None = None
        self._bot_user_id: str | None = None
        self._lock = asyncio.Lock()

    async def ensure_bot_user_id(self) -> str | None:
        """The bot's user id, resolved on first need; an id that could not be resolved is tried again next call.

        One layer owns this (the hub, shared by every source on the socket): a source start that finds no id
        spends one ``_resolve_bot_user_id`` attempt budget, and the next reconcile gets a fresh one. Not under
        ``_lock``: the retries sleep, and the lock also guards event fan-out to the sources already running.
        """
        if self._bot_user_id is None:
            self._bot_user_id = await _resolve_bot_user_id(self._bot_token)
        return self._bot_user_id

    async def attach(self, sub: Subscriber) -> None:
        """Register a subscriber; lazily open the socket on the first one."""
        async with self._lock:
            self._subscribers.add(sub)
            if self._handler is None:
                try:
                    await self._start()
                except Exception:
                    # Don't leave a dead subscriber (and its queue) registered if
                    # the socket never opened — it would leak and accumulate events.
                    self._subscribers.discard(sub)
                    raise

    async def detach(self, sub: Subscriber) -> None:
        """Unregister a subscriber; close the socket once the last one leaves."""
        async with self._lock:
            self._subscribers.discard(sub)
            if not self._subscribers and self._handler is not None:
                await self._stop()

    async def _fanout(self, event: dict, hint: str) -> None:
        async with self._lock:
            subs = list(self._subscribers)  # snapshot under lock: attach/detach may mutate mid-dispatch
        results = await asyncio.gather(*(s(event, hint) for s in subs), return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                logger.warning("Slack hub: subscriber raised during fan-out", exc_info=r)

    async def _start(self) -> None:
        from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
        from slack_bolt.app.async_app import AsyncApp

        app = AsyncApp(token=self._bot_token)

        for event_type in ("message", "app_mention", "reaction_added"):
            app.event(event_type)(self._make_listener(event_type))

        handler = AsyncSocketModeHandler(app, self._app_token)
        # connect_async() opens the WebSocket and starts Bolt's background receive
        # loop, then returns. start_async() would block forever on asyncio.sleep(inf)
        # — WatchRunner.run() already owns the long-lived loop.
        await handler.connect_async()
        self._handler = handler
        logger.info("Slack hub started (socket mode): subscribers=%d", len(self._subscribers))

    def _make_listener(self, hint: str) -> Callable[..., Awaitable[None]]:
        async def _listener(event: dict, **kwargs: Any) -> None:
            await self._fanout(event, hint)

        return _listener

    async def _stop(self) -> None:
        if self._handler is not None:
            await self._handler.close_async()
        self._handler = None
        logger.info("Slack hub stopped (no subscribers remaining)")


# Process-level registry, keyed by token pair.
_HUBS: dict[tuple[str, str], _SlackHub] = {}
_HUBS_LOCK = asyncio.Lock()


async def get_or_create_hub(bot_token: str, app_token: str) -> _SlackHub:
    """Return the shared hub for this token pair, creating it on first use."""
    key = (bot_token, app_token)
    async with _HUBS_LOCK:
        hub = _HUBS.get(key)
        if hub is None:
            hub = _SlackHub(bot_token, app_token)
            _HUBS[key] = hub
        return hub


_BOT_ID_ATTEMPTS = 3
_BOT_ID_BACKOFF_SECONDS = 1.0


async def _resolve_bot_user_id(
    token: str, *, attempts: int = _BOT_ID_ATTEMPTS, backoff: float | None = None
) -> str | None:
    """Ask Slack who the bot is, retrying transient failures; ``None`` once *attempts* are spent.

    The id backs the own-message and ``require_mention`` filters, so a silent ``None``
    would turn them off for the life of the process. Callers that need the filters must
    treat ``None`` as "unknown" and refuse to run.
    """
    from slack_sdk import WebClient

    delay = _BOT_ID_BACKOFF_SECONDS if backoff is None else backoff
    loop = asyncio.get_running_loop()
    client = WebClient(token=token)
    for attempt in range(1, attempts + 1):
        try:
            resp = await loop.run_in_executor(None, client.auth_test)
            user_id = resp.get("user_id")
            if user_id:
                return str(user_id)
            raise ValueError("auth.test response has no user_id")
        except Exception as exc:
            logger.warning("Slack: auth.test failed (attempt %d/%d): %s", attempt, attempts, exc)
            if attempt < attempts:
                await asyncio.sleep(delay * 2 ** (attempt - 1))
    return None
