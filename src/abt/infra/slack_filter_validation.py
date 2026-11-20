"""Credential-free, static validation for the Slack trigger ``filter:`` block.

Lives in ``abt.infra`` — a dependency-free leaf layer — rather than in
``abt.watch`` or ``abt.triggers`` themselves, because both packages need it:
the compile-time discovery path (``abt.triggers.discover_triggers``) and the
runtime construction path (``abt.watch.sources.slack.SlackBoltEventSource``).
Putting it in either of those two would make one import the other, and
``abt.watch.runner`` already imports ``abt.triggers`` — creating a cycle.
"""

from __future__ import annotations

from typing import Any


def _validate_bool_or_scoped(key: str, raw: Any) -> None:
    """Raise on a malformed ``ignore_bots``/``ignore_humans`` value.

    Accepts a plain bool (applies to every event type) or a ``{events: [...]}``
    mapping (applies only to those event types — mirrors ``ignore_users``
    entries, which already gained this shape).
    """
    if isinstance(raw, bool):
        return
    if not isinstance(raw, dict):
        raise ValueError(f"filter.{key} must be true, false, or a {{events: [...]}} mapping, got {raw!r}")
    extra = set(raw) - {"events"}
    if extra:
        raise ValueError(f"filter.{key} mapping has unknown key(s) {sorted(extra)} — expected 'events'")
    events = raw.get("events")
    if not isinstance(events, list) or not events or not all(isinstance(e, str) and e for e in events):
        raise ValueError(f"filter.{key} mapping needs 'events' as a non-empty list of event-type strings")


def _dropped_event_types(raw: Any) -> set[str] | None:
    """The event types a resolved ``ignore_bots``/``ignore_humans`` value drops.

    ``None`` means "every event type" (plain ``true``); an empty set means "none"
    (plain ``false``); otherwise the mapping's own ``events`` list.
    """
    if isinstance(raw, dict):
        return set(raw["events"])
    return None if raw else set()


#: The event types a Slack trigger watches when its ``config.events`` is
#: omitted entirely. Must match ``SlackBoltEventSource``'s own default
#: (``self._config.get("events", list(DEFAULT_SLACK_EVENTS))``) — this is the
#: single source of truth for that default so the two can't silently drift
#: apart again.
DEFAULT_SLACK_EVENTS = ("message", "thread_reply")


def validate_slack_filter(filt: dict[str, Any], events: list[str] | None = None) -> None:
    """Raise ``ValueError`` on a structurally invalid Slack trigger ``filter:`` block.

    *events* is the trigger's own ``config.events`` list, used to check whether
    ``ignore_bots``/``ignore_humans`` drop every event type the trigger actually
    watches; pass ``None`` (or omit it) to fall back to ``DEFAULT_SLACK_EVENTS``,
    matching what the trigger will actually watch at runtime when its own
    ``config.events`` is omitted too.

    Deliberately does *not* check ``filter.ignore_users`` being a list at all —
    that stays the lenient warn-and-ignore behavior ``SlackBoltEventSource._resolve_ignore_users``
    already implements, since it's pre-existing behaviour with real configs relying on it.
    Only the ``{id, events}``/``{events}`` mapping shapes below are held to a stricter "raise"
    standard, since no ``main`` config can hit them yet.
    """
    ignore_bots = filt.get("ignore_bots", True)
    ignore_humans = filt.get("ignore_humans", False)
    _validate_bool_or_scoped("ignore_bots", ignore_bots)
    _validate_bool_or_scoped("ignore_humans", ignore_humans)
    bots_dropped = _dropped_event_types(ignore_bots)
    humans_dropped = _dropped_event_types(ignore_humans)
    watched = set(events) if events else set(DEFAULT_SLACK_EVENTS)
    never_fires = all(
        (bots_dropped is None or event_type in bots_dropped)
        and (humans_dropped is None or event_type in humans_dropped)
        for event_type in watched
    )
    if never_fires:
        raise ValueError(
            "filter drops every event type this trigger watches (bots and humans alike), so it "
            "can never fire. Narrow ignore_bots/ignore_humans to specific event types, set one to "
            "false, or disable the trigger (enabled: false) if you don't want it to fire at all."
        )
    raw_ignore_users = filt.get("ignore_users")
    if not isinstance(raw_ignore_users, list):
        return
    for entry in raw_ignore_users:
        if isinstance(entry, str):
            continue
        if not isinstance(entry, dict):
            raise ValueError(
                f"filter.ignore_users entry {entry!r} must be a Slack user ID string or a {{id, events}} mapping"
            )
        extra = set(entry) - {"id", "events"}
        if extra:
            raise ValueError(
                f"filter.ignore_users entry {entry!r} has unknown key(s) {sorted(extra)} — expected 'id' and 'events'"
            )
        entry_id = entry.get("id")
        entry_events = entry.get("events")
        if not isinstance(entry_id, str) or not entry_id:
            raise ValueError(f"filter.ignore_users entry {entry!r} needs a non-empty 'id' (Slack user ID)")
        if (
            not isinstance(entry_events, list)
            or not entry_events
            or not all(isinstance(e, str) and e for e in entry_events)
        ):
            raise ValueError(
                f"filter.ignore_users entry {entry!r} needs 'events' as a non-empty list of event-type strings"
            )


__all__ = ["DEFAULT_SLACK_EVENTS", "validate_slack_filter"]
