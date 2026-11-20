"""Tests for SlackBoltEventSource's event-to-TriggerEvent mapping.

Focus: does a single Slack occurrence delivered as two separate hub hints
(``message`` + ``app_mention`` — Slack sends both for a message that mentions
the bot) ever produce two *independently dispatched* TriggerEvents that could
bypass the trigger-plane dedup cooldown in ``WatchRunner._stream_source``?
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from abt.watch.models import TriggerConfig
from abt.watch.sources.slack import SlackBoltEventSource


def _make_source(filter_overrides: dict | None = None, **config_overrides: object) -> SlackBoltEventSource:
    config = {"channel_ids": ["C0MOCK00001"], "events": ["message", "reaction_added", "thread_reply"]}
    config.update(config_overrides)
    filt: dict = filter_overrides or {}
    trigger = TriggerConfig(name="t", type="slack", config=config, filter=filt)
    source = SlackBoltEventSource(trigger)
    source._bot_user_id = "UBOT"
    return source


def _drain(source: SlackBoltEventSource) -> list:
    items = []
    while not source._queue.empty():
        items.append(source._queue.get_nowait())
    return items


def test_dedup_identity_is_invariant_to_event_type_hint() -> None:
    """The same raw Slack event delivered under a different hint must still resolve
    to the same event_id/thread_id — the WatchRunner dedup key is built from those
    two fields only (not event_type), so identical identity here is what makes the
    trigger-plane cooldown collapse the duplicate hub delivery into one dispatch."""
    source = _make_source(events=["message", "app_mention", "reaction_added", "thread_reply"])
    raw_event = {"channel": "C0MOCK00001", "user": "U1", "text": "hi <@UBOT>", "ts": "1700000000.000100"}

    asyncio.run(source._process_event(dict(raw_event), event_type_hint="message"))
    asyncio.run(source._process_event(dict(raw_event), event_type_hint="app_mention"))

    events = _drain(source)
    assert len(events) == 2  # the source itself doesn't dedup — WatchRunner does
    assert events[0].event_id == events[1].event_id == "1700000000.000100"
    assert events[0].thread_id == events[1].thread_id == "1700000000.000100"
    assert events[0].scope_id == events[1].scope_id == "C0MOCK00001"
    # event_type does differ (message vs app_mention) — proving it's NOT part of
    # the identity the dedup key is built from is the point of this test.
    assert events[0].event_type != events[1].event_type


def test_app_mention_hint_dropped_when_not_in_configured_events() -> None:
    """Reproduces the trigger config exactly (events: [message, reaction_added,
    thread_reply], no app_mention): the app_mention-hinted delivery of the same
    message must never even reach the queue, let alone dispatch a second time."""
    source = _make_source()  # events wanted: message, reaction_added, thread_reply
    raw_event = {"channel": "C0MOCK00001", "user": "U1", "text": "hi <@UBOT>", "ts": "1700000000.000100"}

    asyncio.run(source._process_event(dict(raw_event), event_type_hint="message"))
    asyncio.run(source._process_event(dict(raw_event), event_type_hint="app_mention"))

    events = _drain(source)
    assert len(events) == 1
    assert events[0].event_type == "message"


def test_fresh_top_level_message_thread_id_is_its_own_ts() -> None:
    """A brand-new top-level message has no thread_ts yet — thread_id falls back to
    the message's own ts. This is the value later handed to conversations.replies,
    which is exactly what can race Slack's read-after-write window."""
    source = _make_source()
    raw_event = {"channel": "C0MOCK00001", "user": "U1", "text": "no mention here", "ts": "1700000000.000200"}

    asyncio.run(source._process_event(raw_event, event_type_hint="message"))

    events = _drain(source)
    assert len(events) == 1
    assert events[0].thread_id == "1700000000.000200"
    assert events[0].event_id == "1700000000.000200"


def test_ignore_users_plain_id_drops_reaction() -> None:
    """A plain-string ignore_users entry is ignored for every event type, including reactions."""
    source = _make_source(filter_overrides={"ignore_users": ["UIGNORED"]})
    reaction_event = {
        "user": "UIGNORED",
        "reaction": "thumbsup",
        "item": {"channel": "C0MOCK00001", "ts": "1700000000.000300"},
        "event_ts": "1700000000.000301",
    }

    asyncio.run(source._enqueue_reaction(reaction_event))

    events = _drain(source)
    assert len(events) == 0


def test_ignore_users_scoped_entry_allows_reactions() -> None:
    """A {id, events} entry only ignores the listed event types, letting reactions through."""
    source = _make_source(
        filter_overrides={"ignore_users": [{"id": "UIGNORED", "events": ["message", "thread_reply"]}]},
    )
    reaction_event = {
        "user": "UIGNORED",
        "reaction": "morning_glow",
        "item": {"channel": "C0MOCK00001", "ts": "1700000000.000400"},
        "event_ts": "1700000000.000401",
    }

    asyncio.run(source._enqueue_reaction(reaction_event))

    events = _drain(source)
    assert len(events) == 1
    assert events[0].event_type == "reaction_added"
    assert events[0].user_id == "UIGNORED"


def test_ignore_users_scoped_entry_still_drops_messages() -> None:
    """A {id, events} entry still drops the event types it lists (here: message)."""
    source = _make_source(
        filter_overrides={"ignore_users": [{"id": "UIGNORED", "events": ["message", "thread_reply"]}]},
    )
    raw_event = {
        "channel": "C0MOCK00001",
        "user": "UIGNORED",
        "text": "should be dropped",
        "ts": "1700000000.000500",
    }

    asyncio.run(source._process_event(raw_event, event_type_hint="message"))

    events = _drain(source)
    assert len(events) == 0


def test_ignore_users_scoped_entry_drops_thread_replies() -> None:
    """A {id, events} entry listing thread_reply drops thread replies from that user."""
    source = _make_source(
        filter_overrides={"ignore_users": [{"id": "UIGNORED", "events": ["message", "thread_reply"]}]},
    )
    raw_event = {
        "channel": "C0MOCK00001",
        "user": "UIGNORED",
        "text": "replying in thread",
        "ts": "1700000000.000600",
        "thread_ts": "1700000000.000100",
    }

    asyncio.run(source._process_event(raw_event, event_type_hint="message"))

    events = _drain(source)
    assert len(events) == 0


def test_ignore_users_scoped_entry_allows_app_mention() -> None:
    """A {id, events} entry not listing app_mention lets it through from that user."""
    source = _make_source(
        events=["message", "app_mention", "reaction_added", "thread_reply"],
        filter_overrides={"ignore_users": [{"id": "UIGNORED", "events": ["message", "thread_reply"]}]},
    )
    raw_event = {
        "channel": "C0MOCK00001",
        "user": "UIGNORED",
        "text": "hey <@UBOT>",
        "ts": "1700000000.000700",
    }

    asyncio.run(source._process_event(raw_event, event_type_hint="app_mention"))

    events = _drain(source)
    assert len(events) == 1
    assert events[0].event_type == "app_mention"


def test_ignore_users_mixed_plain_and_scoped_entries() -> None:
    """A plain ID and a scoped entry coexist in the same list, each applying its own scope."""
    source = _make_source(
        filter_overrides={
            "ignore_users": ["UEVERYWHERE", {"id": "USCOPED", "events": ["message"]}],
        },
    )
    everywhere_reaction = {
        "user": "UEVERYWHERE",
        "reaction": "thumbsup",
        "item": {"channel": "C0MOCK00001", "ts": "1700000000.000800"},
        "event_ts": "1700000000.000801",
    }
    scoped_reaction = {
        "user": "USCOPED",
        "reaction": "thumbsup",
        "item": {"channel": "C0MOCK00001", "ts": "1700000000.000900"},
        "event_ts": "1700000000.000901",
    }

    asyncio.run(source._enqueue_reaction(everywhere_reaction))
    asyncio.run(source._enqueue_reaction(scoped_reaction))

    events = _drain(source)
    assert len(events) == 1
    assert events[0].user_id == "USCOPED"


class _FakeWebClient:
    """Stands in for ``slack_sdk.WebClient``; ``auth_test`` fails ``failures`` times, then succeeds."""

    failures = 0
    calls = 0

    def __init__(self, token: str) -> None:
        pass

    def auth_test(self) -> dict:
        type(self).calls += 1
        if type(self).calls <= type(self).failures:
            raise RuntimeError("ratelimited")
        return {"user_id": "UBOT"}


def _fake_client(monkeypatch, *, failures: int) -> type[_FakeWebClient]:
    client = type("Client", (_FakeWebClient,), {"failures": failures, "calls": 0})
    # A stand-in module keeps these tests independent of the optional ``slack`` extra, which CI does not install.
    fake_sdk = types.ModuleType("slack_sdk")
    fake_sdk.WebClient = client  # type: ignore[attr-defined]  # attribute set on a bare module
    monkeypatch.setitem(sys.modules, "slack_sdk", fake_sdk)
    return client


def test_resolve_bot_user_id_retries_transient_failures(monkeypatch, caplog) -> None:
    from abt.watch.sources._slack_hub import _resolve_bot_user_id

    client = _fake_client(monkeypatch, failures=2)
    with caplog.at_level("WARNING", logger="abt.watch.sources._slack_hub"):
        assert asyncio.run(_resolve_bot_user_id("xoxb-fake", backoff=0)) == "UBOT"
    assert client.calls == 3
    assert "auth.test failed (attempt 1/3)" in caplog.text


def test_resolve_bot_user_id_gives_up_loudly(monkeypatch, caplog) -> None:
    from abt.watch.sources._slack_hub import _resolve_bot_user_id

    _fake_client(monkeypatch, failures=99)
    with caplog.at_level("WARNING", logger="abt.watch.sources._slack_hub"):
        assert asyncio.run(_resolve_bot_user_id("xoxb-fake", backoff=0)) is None
    assert caplog.text.count("auth.test failed") == 3


def test_start_refuses_when_filters_need_an_unknown_bot_id(monkeypatch) -> None:
    """Without the id, require_mention and own-message filtering are silently off, so the
    source must not start (the runner retries it on the next reconcile)."""
    _fake_client(monkeypatch, failures=99)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.setattr("abt.watch.sources._slack_hub._BOT_ID_BACKOFF_SECONDS", 0)
    source = _make_source({"require_mention": True})
    source._bot_user_id = None

    with pytest.raises(RuntimeError, match="could not resolve the bot's user id"):
        asyncio.run(source.start())
    assert source._running is False


def test_start_recovers_once_auth_test_succeeds(monkeypatch) -> None:
    _fake_client(monkeypatch, failures=1)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.setattr("abt.watch.sources._slack_hub._BOT_ID_BACKOFF_SECONDS", 0)
    source = _make_source({"require_mention": True})
    source._bot_user_id = None

    asyncio.run(source.start())
    assert source._bot_user_id == "UBOT"
    assert source._running is True


def test_require_mention_drops_everything_while_the_bot_id_is_unknown() -> None:
    source = _make_source({"require_mention": True})
    source._bot_user_id = None

    asyncio.run(
        source._process_event(
            {"channel": "C0MOCK00001", "user": "U1", "text": "hi", "ts": "1.0"}, event_type_hint="message"
        )
    )
    asyncio.run(
        source._process_event(
            {"channel": "C0MOCK00001", "user": "U1", "text": "hi <@UBOT>", "ts": "2.0"}, event_type_hint="message"
        )
    )

    assert _drain(source) == []


def _stub_socket_mode(monkeypatch) -> None:
    """Replace Bolt's app and Socket Mode handler so a hub can start without a network."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-fake")
    monkeypatch.setattr("abt.watch.sources._slack_hub._BOT_ID_BACKOFF_SECONDS", 0)
    monkeypatch.setattr("abt.watch.sources._slack_hub._HUBS", {})

    class _Handler:
        def __init__(self, app, token) -> None:
            pass

        async def connect_async(self) -> None:
            pass

        async def close_async(self) -> None:
            pass

    class _App:
        def __init__(self, token) -> None:
            pass

        def event(self, _type):
            return lambda fn: fn

    monkeypatch.setitem(sys.modules, "slack_bolt", types.ModuleType("slack_bolt"))
    for name, attr, obj in (
        ("slack_bolt.app.async_app", "AsyncApp", _App),
        ("slack_bolt.adapter.socket_mode.async_handler", "AsyncSocketModeHandler", _Handler),
    ):
        module = types.ModuleType(name)
        setattr(module, attr, obj)
        monkeypatch.setitem(sys.modules, name, module)


def test_socket_mode_start_spends_one_auth_test_budget_when_the_bot_id_is_unknown(monkeypatch) -> None:
    client = _fake_client(monkeypatch, failures=99)
    _stub_socket_mode(monkeypatch)
    source = _make_source({"require_mention": True})
    source._bot_user_id = None

    with pytest.raises(RuntimeError, match="could not resolve the bot's user id"):
        asyncio.run(source.start())

    assert client.calls == 3


def test_a_start_cancelled_during_identity_resolution_leaves_no_subscriber_on_the_hub(monkeypatch) -> None:
    import time

    client = _fake_client(monkeypatch, failures=0)
    client.auth_test = lambda self: time.sleep(0.3) or {"user_id": "UBOT"}  # type: ignore[method-assign,assignment]
    _stub_socket_mode(monkeypatch)
    source = _make_source({"require_mention": True})
    source._bot_user_id = None

    async def scenario() -> int:
        from abt.watch.sources import _slack_hub

        task = asyncio.create_task(source.start())
        await asyncio.sleep(0.1)  # attached, waiting on auth.test
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        (hub,) = _slack_hub._HUBS.values()
        return len(hub._subscribers)

    assert asyncio.run(scenario()) == 0
