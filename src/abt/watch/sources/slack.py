"""Slack event source — powered by slack-bolt for robust event handling."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from typing import Any

from abt.infra.slack_filter_validation import DEFAULT_SLACK_EVENTS, validate_slack_filter
from abt.log import get_logger
from abt.watch.models import TriggerConfig, TriggerEvent
from abt.watch.sources._backoff import capped_exponential_backoff
from abt.watch.sources._slack_progress import DEFAULT_PROGRESS_TEXT as _DEFAULT_PROGRESS_TEXT
from abt.watch.sources._slack_progress import (
    NULL_PROGRESS_HANDLE,
    REACTION_INDICATOR,
    STATUS_INDICATOR,
    ProgressHandle,
    StatusRefs,
    clear_slack_progress,
    start_slack_progress,
)

logger = get_logger(__name__)

_NO_BOT_IDENTITY_MESSAGE = (
    "Slack: could not resolve the bot's user id via auth.test, so the ignore_bots / ignore_humans / "
    "require_mention filters cannot be enforced; not starting this source (it is retried on the next reconcile)"
)

# Events that Slack only delivers via Socket Mode (not HTTP poll).
_SOCKET_ONLY_EVENTS: frozenset[str] = frozenset({"reaction_added", "app_mention"})

#: Slack delivers these as ``type: message`` too, but they're not authored
#: content — ``ts`` on them is the event's own timestamp (or absent), not a
#: real message's, so treating them as a new top-level message sends
#: conversations.replies a ts that will never resolve (permanent
#: thread_not_found, not a transient indexing race).
_NON_CONTENT_MESSAGE_SUBTYPES: frozenset[str] = frozenset(
    {
        "message_deleted",
        "message_changed",
        "message_replied",
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "channel_archive",
        "channel_unarchive",
        "group_join",
        "group_leave",
        "group_topic",
        "group_purpose",
        "group_name",
        "group_archive",
        "group_unarchive",
        "pinned_item",
        "unpinned_item",
    }
)

#: Cap on in-flight queued events so a stalled consumer (e.g. the dispatch
#: semaphore in watch/dispatcher.py saturated) can't grow memory unbounded
#: during a sustained burst. Overflow drops the newest event (logged) rather
#: than blocking the hub callback or growing without limit.
_DEFAULT_QUEUE_MAXSIZE = 1000

#: Bound on the ``conversations.replies`` round trip that resolves a reacted-to
#: message's thread root. The lookup is best-effort — on timeout the reaction
#: still dispatches, just with the pre-fix ``item.ts`` as its thread id — so this
#: only decides how long a triggered run waits before giving up on resuming its
#: conversation.
_THREAD_ROOT_LOOKUP_TIMEOUT_SECONDS = 5.0


class SlackBoltEventSource:
    """Slack event source using slack-bolt (Socket Mode or HTTP).

    Handles reconnection, rate limiting, and event deduplication automatically.
    Falls back to poll mode when Socket Mode is unavailable.
    """

    def __init__(self, trigger: TriggerConfig, *, credentials: dict[str, Any] | None = None) -> None:
        self._config = trigger.config
        self._filter = trigger.filter
        self._credentials = credentials or {}
        self._credentials_ns: str | None = trigger.credentials
        self._channel_ids: set[str] = set(self._config.get("channel_ids", []))
        self._events_wanted: set[str] = set(self._config.get("events", list(DEFAULT_SLACK_EVENTS)))
        self.validate_filter(self._filter, events=list(self._events_wanted))
        self._ignore_bots_always, self._ignore_bots_events = self._resolve_ignore_flag("ignore_bots", True)
        self._ignore_humans_always, self._ignore_humans_events = self._resolve_ignore_flag("ignore_humans", False)
        self._ignore_users, self._ignore_users_scoped = self._resolve_ignore_users()
        self._require_mention: bool = self._filter.get("require_mention", False)
        self._require_mention_in_thread_only: bool = self._filter.get("require_mention_in_thread_only", False)
        self._queue: asyncio.Queue[TriggerEvent] = asyncio.Queue(maxsize=self._resolve_queue_maxsize())
        self._running = False
        self._hub: Any = None
        self._bot_user_id: str | None = None
        self._bot_token: str | None = None
        # Both dormant by default (opt-in), same "arming is a deliberate choice"
        # convention as `enabled: false` elsewhere in the watch config. Either,
        # both, or neither may be set per trigger.
        self._progress_enabled: bool = bool(self._config.get("progress", False))
        self._progress_text: str = str(self._config.get("progress_text") or _DEFAULT_PROGRESS_TEXT)
        self._progress_reaction: str | None = self._config.get("progress_reaction") or None
        # Strong refs to in-flight reaction handlers; see _spawn_reaction.
        self._reaction_tasks: set[asyncio.Task[None]] = set()

    def _resolve_queue_maxsize(self) -> int:
        """Read ``queue_maxsize`` from trigger config, falling back to the default
        on missing/invalid/non-positive values (0 would mean *unbounded* to
        ``asyncio.Queue`` — exactly the bug this cap exists to prevent)."""
        raw = self._config.get("queue_maxsize", _DEFAULT_QUEUE_MAXSIZE)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.warning("Slack: queue_maxsize=%r is not an int; using default %d", raw, _DEFAULT_QUEUE_MAXSIZE)
            return _DEFAULT_QUEUE_MAXSIZE
        if value <= 0:
            logger.warning("Slack: queue_maxsize must be > 0 (got %r); using default %d", raw, _DEFAULT_QUEUE_MAXSIZE)
            return _DEFAULT_QUEUE_MAXSIZE
        return value

    #: Re-exposed here so existing call sites (``self.validate_filter(...)`` in
    #: ``__init__``, and any test/caller referring to
    #: ``SlackBoltEventSource.validate_filter``) keep working — the actual
    #: implementation lives in ``abt.infra`` so ``abt.triggers`` can validate a
    #: Slack filter at compile time without importing this runtime module (see
    #: ``abt.infra.slack_filter_validation`` docstring for why).
    validate_filter = staticmethod(validate_slack_filter)

    def _resolve_ignore_flag(self, key: str, default: bool) -> tuple[bool, set[str] | None]:
        """Read a boolean-or-scoped filter flag (``ignore_bots``/``ignore_humans``).

        A plain bool applies to every event type. A
        ``{events: [...]}`` mapping applies only to those event types — e.g. so
        ``ignore_humans`` can drop human messages while still letting human
        reactions through, mirroring the ``ignore_users`` ``{id, events}`` shape.
        Entries are assumed already validated — see ``validate_filter``, called
        from ``__init__`` before this runs.

        Returns ``(always, scoped_events)``: for the plain-bool form, *always*
        is that bool and *scoped_events* is ``None``; for the mapping form,
        *always* is ``False`` (a mapping is never "every event type" by
        definition) and *scoped_events* is the configured set.
        """
        raw = self._filter.get(key, default)
        if isinstance(raw, dict):
            return False, set(raw.get("events", []))
        return bool(raw), None

    @staticmethod
    def _flag_applies(always: bool, scoped_events: set[str] | None, event_type: str) -> bool:
        """True if a flag resolved by ``_resolve_ignore_flag`` applies to *event_type*."""
        return event_type in scoped_events if scoped_events is not None else always

    def _ignore_bots_for(self, event_type: str) -> bool:
        return self._flag_applies(self._ignore_bots_always, self._ignore_bots_events, event_type)

    def _ignore_humans_for(self, event_type: str) -> bool:
        return self._flag_applies(self._ignore_humans_always, self._ignore_humans_events, event_type)

    def _resolve_ignore_users(self) -> tuple[set[str], dict[str, set[str]]]:
        """Read ``filter.ignore_users`` into (ids ignored for every event type, ids ignored
        only for specific event types), warning and ignoring the filter on a bad top-level
        type (e.g. ``null`` or a bare string) instead of raising and preventing the trigger
        from starting.

        Each list entry is either a plain Slack user ID (ignored everywhere) or a
        ``{id, events}`` mapping (ignored only for those event types, e.g. so a reaction
        still gets through while messages don't). Entries are assumed already validated —
        see ``validate_filter``, called from ``__init__`` before this runs.
        """
        raw = self._filter.get("ignore_users")
        if raw is None:
            return set(), {}
        if not isinstance(raw, list):
            logger.warning(
                "Slack trigger filter.ignore_users must be a list, got %r — ignoring filter",
                type(raw).__name__,
            )
            return set(), {}
        always: set[str] = set()
        scoped: dict[str, set[str]] = {}
        for entry in raw:
            if isinstance(entry, str):
                always.add(entry)
            elif isinstance(entry, dict):
                scoped[entry["id"]] = set(entry["events"])
        return always, scoped

    def _should_ignore_user(self, event_type: str, user: str | None) -> bool:
        """True if *user* is in ``ignore_users``, unscoped or scoped to *event_type*."""
        if user is None:
            return False
        if user in self._ignore_users:
            return True
        events = self._ignore_users_scoped.get(user)
        return events is not None and event_type in events

    @staticmethod
    def _clean(value: Any) -> str:
        """Drop unresolved ``{{ env_var(...) }}`` placeholders so the env fallback isn't shadowed.

        Trigger ``config:`` comes straight from the compiled workflow (not through
        ``abt.secrets.deep_resolve``), so a literal template here means it was never resolved.
        """
        s = str(value or "")
        return "" if s.strip().startswith("{{") and "env_var(" in s else s

    @staticmethod
    def _drop(reason: str, **ctx: Any) -> None:
        """Log why an event was filtered out — answers 'why didn't the bot respond?'."""
        logger.debug("Slack: dropped event (%s)%s", reason, f" {ctx}" if ctx else "")

    def _needs_bot_identity(self) -> bool:
        """True when a configured filter compares events against the bot's own user id."""
        return bool(
            self._ignore_bots_always
            or self._ignore_bots_events
            or self._ignore_humans_always
            or self._ignore_humans_events
            or self._require_mention
            or self._require_mention_in_thread_only
        )

    def _is_bot_event(self, event: dict) -> bool:
        """True if the event is bot/system-originated: carries ``bot_id``, has
        ``subtype == "bot_message"``, or was posted by our own bot user (Slack
        delivers some bot messages as a plain ``user`` without ``bot_id``)."""
        return bool(
            event.get("bot_id")
            or event.get("subtype") == "bot_message"
            or (self._bot_user_id and event.get("user") == self._bot_user_id)
        )

    def _enqueue(self, item: TriggerEvent) -> None:
        """Queue an event, dropping (and loudly logging) on overflow instead of
        growing unbounded — a missed trigger is user-visible, so this must not
        be silent (unlike ``_drop``, which filters out events by design)."""
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.warning(
                "Slack: event queue full (maxsize=%d) — dropping event_type=%s scope_id=%s. "
                "The dispatch consumer is falling behind; check for a stuck/slow run.",
                self._queue.maxsize,
                item.event_type,
                item.scope_id,
            )

    def _resolve_tokens(self) -> tuple[str, str]:
        bot_token = (
            self._clean(self._credentials.get("bot_token"))
            or self._clean(self._config.get("bot_token"))
            or os.environ.get("SLACK_BOT_TOKEN", "")
        )
        app_token = (
            self._clean(self._credentials.get("app_token"))
            or self._clean(self._config.get("app_token"))
            or os.environ.get("SLACK_APP_TOKEN", "")
        )
        return bot_token, app_token

    async def _on_hub_event(self, event: dict, hint: str) -> None:
        """Hub fan-out callback: route a shared-socket event into our filters."""
        if not self._running:
            return  # detach races the hub's fanout snapshot — drop late/early events
        if hint == "reaction_added":
            self._spawn_reaction(event)
        else:
            await self._process_event(event, event_type_hint=hint)

    def _spawn_reaction(self, event: dict) -> None:
        """Handle a reaction off the hub's fan-out path.

        ``_SlackHub._fanout`` awaits every subscriber, so a subscriber that waits on
        a Slack round trip backpressures the shared socket for every other source.
        The reaction path now needs one (``conversations.replies``, to find the
        thread root), so it runs as its own task — the same fire-and-forget shape
        the progress indicators use in ``_slack_progress``. The set holds a strong
        reference so the task isn't garbage-collected mid-flight.
        """
        task = asyncio.create_task(self._enqueue_reaction(event))
        self._reaction_tasks.add(task)
        task.add_done_callback(self._on_reaction_task_done)

    def _on_reaction_task_done(self, task: asyncio.Task[None]) -> None:
        """Drop the finished task's reference and surface anything it raised.

        ``_enqueue_reaction`` is written not to raise (the thread-root lookup fails
        open), but a task whose exception nobody retrieves is only reported by the
        event loop at GC time — log it here instead of losing a dropped reaction.
        """
        self._reaction_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Slack: reaction handling failed", exc_info=task.exception())

    async def start(self) -> None:
        bot_token, app_token = self._resolve_tokens()

        if not bot_token:
            raise ValueError("Slack trigger requires bot_token in config or SLACK_BOT_TOKEN env var")
        # Stored unconditionally (not just in the poll-fallback branch below) so
        # start_progress() has a token to call assistant.threads.setStatus with
        # regardless of which transport this source ended up using.
        self._bot_token = bot_token

        if app_token:
            from abt.watch.sources._slack_hub import get_or_create_hub

            # One shared WebSocket per token pair, fanned out to every source.
            # Slack load-balances events across separate connections, so a
            # per-source socket would silently drop a random subset.
            self._hub = await get_or_create_hub(bot_token, app_token)
            await self._hub.attach(self._on_hub_event)
            try:
                self._bot_user_id = await self._hub.ensure_bot_user_id()
            except BaseException:
                # Cancelled mid-start (an SDK caller giving up): the runner never gets a started source to stop.
                await self.stop()
                raise
            if self._bot_user_id is None and self._needs_bot_identity():
                await self.stop()
                raise RuntimeError(_NO_BOT_IDENTITY_MESSAGE)
            self._running = True
            logger.info(
                "Slack event source started (socket mode, shared hub): channels=%s, events=%s",
                sorted(self._channel_ids),
                sorted(self._events_wanted),
            )
        else:
            missing = _SOCKET_ONLY_EVENTS & self._events_wanted
            if missing:
                logger.warning(
                    "Slack: events %s require Socket Mode but no app_token is configured "
                    "(checked credentials namespace, config.app_token, SLACK_APP_TOKEN). "
                    "These events will NOT be received in poll fallback mode.",
                    sorted(missing),
                )
            else:
                logger.warning(
                    "Slack: no app_token — Socket Mode unavailable, falling back to poll mode. "
                    "Set app_token in your credentials profile or SLACK_APP_TOKEN env var."
                )
            self._bot_user_id = await self._resolve_bot_user_id(bot_token)
            if self._bot_user_id is None and self._needs_bot_identity():
                raise RuntimeError(_NO_BOT_IDENTITY_MESSAGE)
            self._running = True
            logger.info(
                "Slack event source started (poll fallback): channels=%s, events=%s",
                sorted(self._channel_ids),
                sorted(self._events_wanted),
            )

    async def stop(self) -> None:
        self._running = False
        # In-flight reaction handlers would finish into a queue nobody drains any
        # more; cancelling them keeps a stopped source from leaving pending tasks
        # behind for the loop to complain about at shutdown.
        for task in list(self._reaction_tasks):
            task.cancel()
        if self._hub is not None:
            await self._hub.detach(self._on_hub_event)
            self._hub = None
        logger.info("Slack event source stopped")

    async def start_progress(
        self, event: TriggerEvent, *, status_refs: StatusRefs | None = None, owner: str = ""
    ) -> ProgressHandle:
        """Set the configured "agent is working" indicator(s) for a just-dispatched event.

        Both `config.progress` (native thread status) and
        `config.progress_reaction` (an emoji on the triggering message) are
        opt-in and independently toggled (dormant by default — a status
        flicker or reaction on every message is not something a
        newly-declared trigger should do without a deliberate choice, same
        spirit as `enabled: false` elsewhere in the watch config). Returns a
        handle the caller awaits `.finish()` on once the dispatched workflow
        completes; see `abt.watch.sources._slack_progress` for why native
        status calls `assistant.threads.setStatus` rather than the newer
        `agents.sessions.setStatus`.
        """
        if not self._bot_token or not (self._progress_enabled or self._progress_reaction):
            return NULL_PROGRESS_HANDLE
        return await start_slack_progress(
            bot_token=self._bot_token,
            channel_id=event.scope_id,
            thread_ts=event.thread_id,
            message_ts=event.event_id,
            status_text=self._progress_text if self._progress_enabled else None,
            reaction=self._progress_reaction,
            status_refs=status_refs,
            owner=owner,
        )

    def progress_wire(self, started: frozenset[str]) -> dict[str, Any] | None:
        """Describe the indicators that were confirmed set, as plain data for a queue.

        Built from what actually landed, not from the config: a reaction whose add failed
        (say, another workflow already added the same emoji) must not be removed by the
        consumer, same as the local handle skips its clear after a failed add. Carries only
        *which* indicators to clear and the credentials namespace to clear them with — never
        the token. The clear targets (channel, thread, message) are already in the
        dispatched event. The status text rides along so a consumer that finishes while another
        request in the thread is still running can put the status back. ``None`` when nothing
        was set.
        """
        if not started:
            return None
        status = STATUS_INDICATOR in started
        return {
            "credentials": self._credentials_ns,
            "status": status,
            "status_text": self._progress_text if status else None,
            "reaction": self._progress_reaction if REACTION_INDICATOR in started else None,
        }

    async def stream(self) -> AsyncIterator[TriggerEvent]:
        """Yield events from internal queue (fed by the shared hub or poll loop)."""
        if self._hub is not None:
            while self._running:
                try:
                    event = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                    yield event
                except TimeoutError:
                    continue
        else:
            async for event in self._poll_fallback():
                yield event

    async def _enqueue_reaction(self, event: dict) -> None:
        """Enqueue a reaction_added event after applying all filter rules.

        Async because resolving the reacted-to message's thread root costs a Slack
        round trip. That lookup runs only once every filter has passed, so a
        reaction outside the ``reactions`` allowlist — or from a bot, an ignored
        user, or an unwatched channel — still costs no API call at all.
        """
        if "reaction_added" not in self._events_wanted:
            return self._drop("reaction_added not in events")
        item = event.get("item", {})
        channel_id = item.get("channel")
        if self._channel_ids and channel_id not in self._channel_ids:
            return self._drop("channel not watched", channel=channel_id)
        if self._ignore_bots_for("reaction_added") and self._bot_user_id and event.get("user") == self._bot_user_id:
            return self._drop("ignore_bots (own reaction)")
        # A reaction payload carries only the reactor's `user`, never `bot_id`/`subtype` —
        # there's no cheap way to ask "is this arbitrary user a bot" without an extra Slack
        # API call. The only reaction we *can* identify as bot-originated is our own, so
        # ignore_humans mirrors ignore_bots's own-reaction check by inverting it: let through
        # only our own bot's reaction, drop everyone else's.
        if self._ignore_humans_for("reaction_added") and self._bot_user_id and event.get("user") != self._bot_user_id:
            return self._drop("ignore_humans (human reaction)")
        if self._should_ignore_user("reaction_added", event.get("user")):
            return self._drop("ignore_users", user=event.get("user"))
        reaction = event.get("reaction", "")
        allowed = self._filter.get("reactions")
        if allowed is not None and not isinstance(allowed, list):
            logger.warning(
                "Slack trigger filter.reactions must be a list, got %r — ignoring filter", type(allowed).__name__
            )
            allowed = None
        if allowed and reaction not in allowed:
            return self._drop("reaction not in allowlist", reaction=reaction)
        self._enqueue(
            TriggerEvent(
                source_type="slack",
                event_type="reaction_added",
                scope_id=channel_id,
                # The reacted-to message's *thread root*, not the message's own ts:
                # a reaction_added payload carries no thread_ts, so item.ts for a
                # reply inside a thread keys a conversation of one and the run
                # starts cold. Falls back to item.ts — see _resolve_thread_root.
                thread_id=await self._resolve_thread_root(channel_id, item.get("ts")),
                user_id=event.get("user"),
                text=reaction,
                raw=event,
                timestamp=float(event.get("event_ts", time.time())),
                # The reaction's own ts, not the reacted-to message's ts (that's
                # thread_id) — so adding/removing/re-adding a reaction, or reacting
                # to a different message in the same thread, are distinct events.
                event_id=event.get("event_ts"),
            )
        )

    async def _resolve_thread_root(self, channel_id: str | None, message_ts: str | None) -> str | None:
        """Return the thread root ts of the reacted-to message, or ``message_ts``.

        A ``reaction_added`` payload carries only ``item.ts`` — the ts of the message
        that was reacted *to* — and no ``thread_ts`` at all. Used verbatim as the
        event's ``thread_id``, a reaction on a reply inside a thread produces a
        different checkpoint key (``slack:{channel}:{reply_ts}``) than every message
        in that same thread (``slack:{channel}:{root_ts}``), so the approval gesture —
        a human reacting to the bot's own draft — is the one turn that starts cold
        instead of resuming the conversation it is approving.

        ``conversations.replies`` answers it: every message in a thread carries the
        root's ts as ``thread_ts``, so the first returned entry is authoritative
        whether Slack leads with the parent or the queried message. A top-level
        message with no replies comes back as itself, with no ``thread_ts`` — which
        is already the right answer.

        Fails open on purpose. No bot token, a missing history scope, a timeout, a
        deleted message, any API error: fall back to ``message_ts``, the pre-fix
        behaviour. A reaction must always still trigger a run.
        """
        if not self._bot_token or not channel_id or not message_ts:
            return message_ts
        try:
            from slack_sdk.web.async_client import AsyncWebClient

            client = AsyncWebClient(token=self._bot_token)
            response = await asyncio.wait_for(
                client.conversations_replies(channel=channel_id, ts=message_ts, limit=1),
                timeout=_THREAD_ROOT_LOOKUP_TIMEOUT_SECONDS,
            )
            messages = response.get("messages") or []
            root = (messages[0].get("thread_ts") or messages[0].get("ts")) if messages else None
            return str(root) if root else message_ts
        except Exception:
            logger.warning(
                "Slack: could not resolve the thread root for a reaction on %s/%s — using the "
                "reacted message's ts instead, so this run won't resume that thread's "
                "conversation. Needs conversations.replies (channels:history / groups:history / "
                "im:history / mpim:history).",
                channel_id,
                message_ts,
                exc_info=True,
            )
            return message_ts

    async def _process_event(self, event: dict, *, event_type_hint: str) -> None:
        """Process a Slack event from bolt handler into TriggerEvent."""
        channel_id = event.get("channel")
        if self._channel_ids and channel_id not in self._channel_ids:
            return self._drop("channel not watched", channel=channel_id)

        subtype = event.get("subtype")
        if subtype in _NON_CONTENT_MESSAGE_SUBTYPES:
            return self._drop("non-content message subtype", subtype=subtype)

        is_bot_event = self._is_bot_event(event)
        thread_ts = event.get("thread_ts") or event.get("ts")
        is_reply = "thread_ts" in event and event.get("thread_ts") != event.get("ts")
        event_type = "thread_reply" if is_reply else event_type_hint

        if self._ignore_bots_for(event_type) and is_bot_event:
            reason = "own message" if event.get("user") == self._bot_user_id else "bot message"
            return self._drop(f"ignore_bots ({reason})")
        if self._ignore_humans_for(event_type) and not is_bot_event:
            return self._drop("ignore_humans (human message)")

        text = event.get("text", "")

        if self._should_ignore_user(event_type, event.get("user")):
            return self._drop("ignore_users", user=event.get("user"))

        # require_mention gates every event.
        # require_mention_in_thread_only is the opt-in, narrower alternative:
        # it gates only thread replies, so a workflow can fire on any new
        # top-level message while still requiring an explicit mention (or
        # reaction, handled separately in _enqueue_reaction) for replies.
        mention_required = self._require_mention or (self._require_mention_in_thread_only and is_reply)
        if mention_required:
            # Unknown id: nothing can count as a mention. start() refuses to run in that state; this keeps
            # the gate shut should an event arrive anyway.
            if not self._bot_user_id or f"<@{self._bot_user_id}>" not in text:
                reason = "require_mention: bot not mentioned"
                if is_reply and not self._require_mention:
                    reason = "require_mention_in_thread_only: bot not mentioned (thread reply)"
                return self._drop(reason)

        if event_type not in self._events_wanted:
            return self._drop("event_type not in events", event_type=event_type)

        self._enqueue(
            TriggerEvent(
                source_type="slack",
                event_type=event_type,
                scope_id=channel_id,
                thread_id=thread_ts,
                user_id=event.get("user"),
                text=text,
                raw=event,
                timestamp=float(event.get("ts", time.time())),
                # The message's own ts, not the thread's — thread_ts repeats for
                # every reply in the thread, which is exactly what collapsed
                # distinct in-thread @bot mentions into one dedup key.
                event_id=event.get("ts"),
            )
        )

    async def _poll_fallback(self) -> AsyncIterator[TriggerEvent]:
        """Fallback: poll conversations.history when no app_token available."""
        from slack_sdk import WebClient

        client = WebClient(token=self._bot_token)
        poll_interval = self._config.get("poll_interval_seconds", 5.0)
        lookback = self._config.get("lookback_seconds", 0)
        latest_ts: dict[str, str] = {}
        channel_errors: dict[str, int] = {}

        while self._running:
            for channel_id in self._channel_ids:
                if channel_id not in latest_ts:
                    latest_ts[channel_id] = str(time.time() - lookback)
                try:
                    loop = asyncio.get_running_loop()
                    response = await loop.run_in_executor(
                        None,
                        lambda cid=channel_id: client.conversations_history(
                            channel=cid, oldest=latest_ts[cid], limit=50, inclusive=False
                        ),
                    )
                    messages = response.get("messages", [])
                    if messages:
                        latest_ts[channel_id] = messages[0].get("ts", latest_ts[channel_id])
                        for msg in reversed(messages):
                            # conversations.history messages don't carry a "channel"
                            # field (it's implicit in the request) — _process_event's
                            # channel filter needs it, so inject it here.
                            await self._process_event({**msg, "channel": channel_id}, event_type_hint="message")
                    channel_errors[channel_id] = 0
                except Exception:
                    errs = channel_errors.get(channel_id, 0) + 1
                    channel_errors[channel_id] = errs
                    if errs == 1 or errs % 10 == 0:
                        logger.warning(
                            "Slack poll fallback failed for %s (attempt %d)",
                            channel_id,
                            errs,
                            exc_info=(errs == 1),
                        )

            while not self._queue.empty():
                yield self._queue.get_nowait()

            if not self._running:
                break

            max_errors = max(channel_errors.values()) if channel_errors else 0
            await asyncio.sleep(capped_exponential_backoff(poll_interval, max_errors))

    @staticmethod
    async def _resolve_bot_user_id(token: str) -> str | None:
        from abt.watch.sources._slack_hub import _resolve_bot_user_id

        return await _resolve_bot_user_id(token)


_warned_no_clear_token: list[bool] = []


async def clear_progress_from_wire(
    progress: dict[str, Any],
    event: dict[str, Any],
    *,
    credentials: dict[str, Any],
    status_refs: StatusRefs | None = None,
    owner: str = "",
) -> None:
    """Clear the indicators :meth:`SlackBoltEventSource.progress_wire` described, in the process that ran the workflow.

    Both arguments come off a queue, so every field is checked rather than trusted.
    The token follows ``_resolve_tokens``' precedence minus inline ``config.bot_token``,
    which a consumer never sees (it has no trigger config) and which is deliberately
    not shipped over the wire.
    """
    bot_token = SlackBoltEventSource._clean(credentials.get("bot_token")) or os.environ.get("SLACK_BOT_TOKEN", "")
    if not bot_token:
        # Missing on every message once it is missing on one, so say it once per process; a consumer
        # that intentionally has no Slack token must not get a warning per request.
        if not _warned_no_clear_token:
            _warned_no_clear_token.append(True)
            logger.warning("Slack progress: no bot token to clear indicators with; set SLACK_BOT_TOKEN on this worker")
        else:
            logger.debug("Slack progress: no bot token to clear indicators with (cosmetic)")
        return
    reaction = progress.get("reaction")
    status_text = progress.get("status_text")
    await clear_slack_progress(
        bot_token=bot_token,
        channel_id=_str_or_none(event.get("scope_id")),
        thread_ts=_str_or_none(event.get("thread_id")),
        message_ts=_str_or_none(event.get("event_id")),
        status=progress.get("status") is True,
        reaction=reaction if isinstance(reaction, str) and reaction else None,
        status_text=status_text if isinstance(status_text, str) and status_text else None,
        status_refs=status_refs,
        owner=owner,
    )


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
