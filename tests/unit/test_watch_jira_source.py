"""Unit tests for :class:`abt.watch.sources.jira.JiraPollEventSource`."""

from __future__ import annotations

import sys
import time
import types
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from abt.watch.models import TriggerConfig


def _iso(offset_seconds: float = 0.0) -> str:
    """A timestamp relative to *now*, in the format Jira's changelog/fields actually use.

    Pruning compares matched timestamps against real wall-clock time, so fixed calendar-date
    fixtures silently become "stale" and get pruned mid-test — every timestamp here must be
    relative to `time.time()`, matching how real Jira transitions are always recent.
    """
    return datetime.fromtimestamp(time.time() + offset_seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def _make_history(created: str, *, field: str = "status", to_string: str = "In Progress") -> SimpleNamespace:
    item = SimpleNamespace(field=field, toString=to_string)
    return SimpleNamespace(created=created, items=[item])


def _make_issue(
    key: str,
    *,
    summary: str = "Test issue",
    status: str = "In Progress",
    assignee_name: str | None = "Alice",
    created: str = "",
    histories: list[SimpleNamespace] | None = None,
) -> SimpleNamespace:
    fields = SimpleNamespace(
        summary=summary,
        status=SimpleNamespace(name=status),
        assignee=SimpleNamespace(displayName=assignee_name) if assignee_name else None,
        created=created,
        updated="2026-01-01T00:00:00.000+0000",
    )
    changelog = SimpleNamespace(histories=histories or [])
    return SimpleNamespace(key=key, fields=fields, changelog=changelog)


def _make_jira_source(
    *,
    jql: str = "project = ENG",
    watch: list[dict[str, str]] | None = None,
    poll_interval: float = 60.0,
    lookback_minutes: int | None = None,
    max_results: int | None = None,
    credentials: dict[str, str] | None = None,
) -> Any:
    from abt.watch.sources.jira import JiraPollEventSource

    config: dict[str, Any] = {
        "jql": jql,
        "watch": watch if watch is not None else [{"field": "status", "to": "In Progress"}],
        "poll_interval_seconds": poll_interval,
    }
    if lookback_minutes is not None:
        config["lookback_minutes"] = lookback_minutes
    if max_results is not None:
        config["max_results"] = max_results
    trigger = TriggerConfig(type="jira", config=config)
    resolved_credentials = (
        credentials
        if credentials is not None
        else {"url": "https://x.atlassian.net", "username": "u", "api_token": "t"}
    )
    src = JiraPollEventSource(trigger, credentials=resolved_credentials)
    src._running = True
    src._client = MagicMock()
    return src


# ---------------------------------------------------------------------------
# Seeding / dedup
# ---------------------------------------------------------------------------


async def test_matches_before_watch_start_do_not_fire() -> None:
    src = _make_jira_source()
    ts = _iso(-60)
    issue = _make_issue("ENG-1", histories=[_make_history(ts)])
    src._client.search_issues.return_value = [issue]

    assert await src._poll_once() == []


async def test_first_poll_fires_changes_made_after_watch_start() -> None:
    """No first-poll seeding: a change landing between start() and the first poll still fires."""
    src = _make_jira_source()
    src._started_at = time.time() - 10
    issue = _make_issue("ENG-1", histories=[_make_history(_iso(-5))])
    src._client.search_issues.return_value = [issue]

    assert len(await src._poll_once()) == 1


async def test_window_reaches_back_to_last_successful_poll_after_outage() -> None:
    """Polls failing for longer than lookback_minutes must not drop the changes made meanwhile."""
    src = _make_jira_source(lookback_minutes=2)
    src._started_at = time.time() - 3600
    src._last_success_at = time.time() - 1800  # 30 minutes of failed polls
    ts = _iso(-20 * 60)  # changed 20 minutes ago — well outside the 2-minute lookback
    src._client.search_issues.return_value = [_make_issue("ENG-1", histories=[_make_history(ts)])]

    result = await src._poll_once()

    assert len(result) == 1
    jql = src._client.search_issues.call_args.args[0]
    assert "AFTER -32m" in jql or "AFTER -33m" in jql  # 30m outage + 2m overlap, ceil'd
    assert src._last_success_at > time.time() - 5


async def test_failed_poll_does_not_advance_the_watermark() -> None:
    src = _make_jira_source()
    src._last_success_at = before = time.time() - 600
    src._client.search_issues.side_effect = RuntimeError("jira down")

    with pytest.raises(RuntimeError):
        await src._poll_once()

    assert src._last_success_at == before


async def test_search_pages_past_max_results() -> None:
    src = _make_jira_source(max_results=2)
    src._started_at = 0.0
    ts = _iso(-30)
    pages = [
        [_make_issue("ENG-1", histories=[_make_history(ts)]), _make_issue("ENG-2", histories=[_make_history(ts)])],
        [_make_issue("ENG-3", histories=[_make_history(ts)])],
    ]
    src._client.search_issues.side_effect = pages

    result = await src._poll_once()

    assert [e.scope_id for e in result] == ["ENG-1", "ENG-2", "ENG-3"]
    assert [c.kwargs["startAt"] for c in src._client.search_issues.call_args_list] == [0, 2]


def _cloud_client(pages: list[list[Any]]) -> Any:
    """A real ``jira.JIRA`` instance that reports Cloud — its ``search_issues`` refuses ``startAt != 0``."""
    from jira import JIRA
    from jira.client import ResultList

    class _CloudJira(JIRA):
        _is_cloud = True  # type: ignore[assignment]

    client = object.__new__(_CloudJira)
    calls: list[dict[str, Any]] = []
    remaining = list(pages)

    def enhanced(jql: str, nextPageToken: str | None = None, **kwargs: Any) -> Any:
        calls.append({"nextPageToken": nextPageToken, **kwargs})
        page = remaining.pop(0)
        return ResultList(page, _nextPageToken=f"tok{len(calls)}" if remaining else None)

    client.enhanced_search_issues = enhanced  # type: ignore[method-assign]
    client.calls = calls  # type: ignore[attr-defined]
    return client


async def test_search_pages_cloud_with_next_page_token() -> None:
    src = _make_jira_source(max_results=2)
    src._started_at = 0.0
    ts = _iso(-30)
    src._client = _cloud_client(
        [
            [_make_issue("ENG-1", histories=[_make_history(ts)]), _make_issue("ENG-2", histories=[_make_history(ts)])],
            [_make_issue("ENG-3", histories=[_make_history(ts)])],
        ]
    )

    result = await src._poll_once()

    assert [e.scope_id for e in result] == ["ENG-1", "ENG-2", "ENG-3"]
    assert [c["nextPageToken"] for c in src._client.calls] == [None, "tok1"]


async def test_capped_poll_keeps_window_and_resumes_after_last_processed_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import abt.watch.sources.jira as jira_mod

    monkeypatch.setattr(jira_mod, "_MAX_ISSUES_PER_POLL", 2)
    src = _make_jira_source(max_results=2)
    src._started_at = 0.0
    src._last_success_at = before = time.time() - 600
    ts = _iso(-300)
    first, second = (_make_issue(k, histories=[_make_history(ts)]) for k in ("ENG-1", "ENG-2"))
    second.fields.updated = _iso(-120)
    src._client.search_issues.return_value = [first, second]

    assert len(await src._poll_once()) == 2
    assert src._last_success_at == before  # watermark held: unseen issues may carry older changes
    assert src._resume_updated_at is not None

    third = _make_issue("ENG-3", histories=[_make_history(ts)])
    src._client.search_issues.return_value = [third]
    result = await src._poll_once()

    jql = src._client.search_issues.call_args.args[0]
    assert "AFTER -12m" in jql or "AFTER -13m" in jql  # original 10m window + 2m overlap, not narrowed
    assert "updated >= -2m" in jql or "updated >= -3m" in jql
    assert [e.scope_id for e in result] == ["ENG-3"]  # past the cap, not dropped
    assert src._resume_updated_at is None
    assert src._last_success_at > time.time() - 5


async def test_second_poll_emits_newly_matched_issue() -> None:
    src = _make_jira_source()
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    ts = _iso(-30)
    issue = _make_issue("ENG-2", histories=[_make_history(ts)])
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 1
    ev = result[0]
    assert ev.source_type == "jira"
    assert ev.event_type == "status_changed"
    assert ev.scope_id == "ENG-2"
    assert ev.thread_id == "ENG-2"
    assert ev.user_id == "Alice"
    assert ev.raw["key"] == "ENG-2"
    assert ev.raw["field"] == "status"
    assert ev.raw["to"] == "In Progress"
    assert ev.raw["matched_at"] == ts
    assert src._fired[("ENG-2", 0)] == ts


async def test_repeated_poll_same_match_does_not_reemit() -> None:
    """Regression: the workflow's own write-back (comment + transition) bumps `updated` again,
    so the issue can still match the JQL window on a later poll — but the changelog timestamp of
    the ORIGINAL matching change hasn't changed, so it must not re-fire."""
    src = _make_jira_source()
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    ts = _iso(-30)
    src._fired[("ENG-3", 0)] = ts
    issue = _make_issue("ENG-3", histories=[_make_history(ts)])
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert result == []


async def test_issue_without_matching_changelog_entry_is_skipped() -> None:
    src = _make_jira_source()
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    issue = _make_issue("ENG-4", histories=[])
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert result == []


async def test_issue_with_older_match_after_newer_one_uses_latest() -> None:
    src = _make_jira_source()
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    newer = _iso(-10)
    issue = _make_issue(
        "ENG-5",
        histories=[
            _make_history(_iso(-60)),
            _make_history(newer),
        ],
    )
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 1
    assert result[0].raw["matched_at"] == newer


# ---------------------------------------------------------------------------
# Multiple watch conditions (and/or across field changes)
# ---------------------------------------------------------------------------


async def test_field_without_to_matches_any_change_to_that_field() -> None:
    """`{field: assignee}` with no `to` fires on ANY assignee change, not one specific value."""
    src = _make_jira_source(watch=[{"field": "assignee"}])
    issue = _make_issue("ENG-6", histories=[_make_history(_iso(-30), field="assignee", to_string="Bob")])
    src._client.search_issues.return_value = [issue]
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible

    result = await src._poll_once()

    assert len(result) == 1
    assert result[0].raw["field"] == "assignee"
    assert result[0].raw["to"] is None


async def test_watch_matches_regardless_of_config_or_jira_casing() -> None:
    """Jira's own JQL matching is case-insensitive — our post-filter must be too, or a config
    like `to: "in-progress"` would silently never match a real `"In-Progress"` transition."""
    src = _make_jira_source(watch=[{"field": "Status", "to": "in-progress"}])
    issue = _make_issue("ENG-16", histories=[_make_history(_iso(-30), field="status", to_string="In-Progress")])
    src._client.search_issues.return_value = [issue]
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible

    result = await src._poll_once()

    assert len(result) == 1


async def test_multiple_watches_each_dedup_independently() -> None:
    """One issue can independently match two different watched conditions (e.g. reassigned AND
    moved to Done in the same window) — both must fire, as two distinct events."""
    src = _make_jira_source(
        watch=[
            {"field": "status", "to": "Done"},
            {"field": "assignee"},
        ]
    )
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    issue = _make_issue(
        "ENG-7",
        histories=[
            _make_history(_iso(-30), field="status", to_string="Done"),
            _make_history(_iso(-20), field="assignee", to_string="Bob"),
        ],
    )
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 2
    fields = {ev.raw["field"] for ev in result}
    assert fields == {"status", "assignee"}


async def test_only_matching_watch_field_fires_not_unrelated_field() -> None:
    src = _make_jira_source(watch=[{"field": "status", "to": "Done"}])
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    # priority changed, but nothing configured watches "priority" — must not fire.
    issue = _make_issue("ENG-8", histories=[_make_history(_iso(-30), field="priority", to_string="High")])
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert result == []


async def test_stale_changelog_entry_outside_lookback_does_not_spuriously_match() -> None:
    """expand=changelog returns an issue's FULL history. An issue returned only because of a
    recent `assignee CHANGED` clause can carry an ancient, unrelated status transition — that
    old entry must not count as a match for a `status` watch just because it's in the changelog."""
    src = _make_jira_source(
        watch=[{"field": "status", "to": "Done"}, {"field": "assignee"}],
        lookback_minutes=5,
    )
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    issue = _make_issue(
        "ENG-17",
        histories=[
            _make_history(_iso(-3600), field="status", to_string="Done"),  # an hour old — stale
            _make_history(_iso(-30), field="assignee", to_string="Bob"),  # recent — real match
        ],
    )
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 1
    assert result[0].event_type == "assignee_changed"


async def test_multiple_polls_with_no_field_change_never_refire() -> None:
    """Even across many consecutive polls, the same unchanged match must never re-fire — there
    is no retry-until-something-happens behavior."""
    src = _make_jira_source()
    ts = _iso(-30)
    issue = _make_issue("ENG-9", histories=[_make_history(ts)])
    src._client.search_issues.return_value = [issue]

    first = await src._poll_once()  # match predates the watch
    assert first == []

    fired_counts = []
    for _ in range(5):
        result = await src._poll_once()
        fired_counts.append(len(result))

    assert fired_counts == [0, 0, 0, 0, 0]


# ---------------------------------------------------------------------------
# `created` watch (new issue detection — distinct from any field CHANGED)
# ---------------------------------------------------------------------------


async def test_created_watch_fires_for_new_issue_with_empty_changelog() -> None:
    """A `created` watch must match purely on fields.created — no changelog entry required,
    since a brand-new issue has no field-change history for its own creation."""
    src = _make_jira_source(watch=[{"created": True}])
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    ts = _iso(-30)
    issue = _make_issue("ENG-10", created=ts, histories=[])
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 1
    ev = result[0]
    assert ev.event_type == "issue_created"
    assert ev.raw["field"] == "created"
    assert ev.raw["to"] is None
    assert ev.raw["matched_at"] == ts


async def test_created_watch_does_not_refire_on_later_poll() -> None:
    src = _make_jira_source(watch=[{"created": True}])
    issue = _make_issue("ENG-11", created=_iso(-30))
    src._client.search_issues.return_value = [issue]

    seeded = await src._poll_once()
    assert seeded == []

    result = await src._poll_once()
    assert result == []


async def test_created_and_change_watches_combine_independently() -> None:
    src = _make_jira_source(watch=[{"created": True}, {"field": "status", "to": "Done"}])
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    issue = _make_issue(
        "ENG-12",
        created=_iso(-30),
        histories=[_make_history(_iso(-20), field="status", to_string="Done")],
    )
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 2
    event_types = {ev.event_type for ev in result}
    assert event_types == {"issue_created", "status_changed"}


def test_poll_jql_created_watch_clause() -> None:
    src = _make_jira_source(watch=[{"created": True}])

    jql = src._poll_jql()

    assert "created >= -" in jql
    assert "CHANGED" not in jql


async def test_created_watch_ignores_issue_returned_only_via_unrelated_field_change() -> None:
    """An issue can be returned by this poll's JQL solely because of an unrelated `field CHANGED`
    clause OR'd alongside a `created` watch — it must not also count as a `created` match unless
    its actual creation time falls inside the lookback window."""
    src = _make_jira_source(
        watch=[{"created": True}, {"field": "status", "to": "Done"}],
        lookback_minutes=5,
    )
    src._started_at = 0.0  # watch started long ago: every in-window match is eligible
    issue = _make_issue(
        "ENG-15",
        created=_iso(-3600),  # created an hour ago — outside the 5-minute lookback window
        histories=[_make_history(_iso(-30), field="status", to_string="Done")],
    )
    src._client.search_issues.return_value = [issue]

    result = await src._poll_once()

    assert len(result) == 1
    assert result[0].event_type == "status_changed"


# ---------------------------------------------------------------------------
# Dedup pruning (bounded memory over a long-running watch process)
# ---------------------------------------------------------------------------


def test_prune_fired_drops_entries_outside_lookback_window() -> None:
    src = _make_jira_source(lookback_minutes=5)
    old_ts = "2020-01-01T00:00:00.000+0000"  # far outside any plausible lookback window
    src._fired[("ENG-13", 0)] = old_ts

    src._prune_fired()

    assert ("ENG-13", 0) not in src._fired


def test_prune_fired_keeps_recent_entries() -> None:
    src = _make_jira_source(lookback_minutes=5)
    src._fired[("ENG-14", 0)] = _iso(-30)

    src._prune_fired()

    assert ("ENG-14", 0) in src._fired


# ---------------------------------------------------------------------------
# JQL construction
# ---------------------------------------------------------------------------


def test_poll_jql_strips_user_order_by_and_wraps_status_change() -> None:
    src = _make_jira_source(jql="project = ENG order by created DESC", watch=[{"field": "status", "to": "In Progress"}])

    jql = src._poll_jql()

    assert jql.startswith('(project = ENG) AND (status CHANGED TO "In Progress" AFTER -')
    assert jql.count("ORDER BY") == 1
    assert jql.endswith("ORDER BY updated ASC")


def test_poll_jql_ors_multiple_watch_conditions() -> None:
    src = _make_jira_source(watch=[{"field": "status", "to": "Done"}, {"field": "assignee"}])

    jql = src._poll_jql()

    assert 'status CHANGED TO "Done" AFTER' in jql
    assert "assignee CHANGED AFTER" in jql
    assert " OR " in jql


def test_duplicate_watch_entries_are_deduped() -> None:
    """A repeated config entry must not create two independent dedup slots for the same
    match — that would double-fire a single real transition."""
    src = _make_jira_source(
        watch=[
            {"field": "status", "to": "Done"},
            {"field": "status", "to": "Done"},
            {"created": True},
            {"created": True},
        ]
    )

    assert len(src._watches) == 2


def test_watch_config_accepts_lone_mapping_missing_list_dash() -> None:
    """`watch: {field: status, to: Done}` (forgetting the list dash) is a common YAML slip —
    treat it as a one-item list instead of crashing on dict-key iteration."""
    from abt.watch.sources.jira import _Watch

    src = _make_jira_source(watch={"field": "status", "to": "Done"})  # type: ignore[arg-type]
    assert src._watches == [_Watch(kind="change", field="status", to="Done")]


def test_watch_config_rejects_non_list_non_mapping() -> None:
    with pytest.raises(ValueError, match="config.watch must be a list"):
        _make_jira_source(watch="status")  # type: ignore[arg-type]


def test_watch_config_rejects_non_mapping_entry() -> None:
    with pytest.raises(ValueError, match="must be mappings"):
        _make_jira_source(watch=["status"])  # type: ignore[list-item]


def test_default_lookback_minutes_derived_from_poll_interval() -> None:
    assert _make_jira_source(poll_interval=60.0)._lookback_minutes == 2
    assert _make_jira_source(poll_interval=300.0)._lookback_minutes == 10


def test_explicit_lookback_minutes_overrides_default() -> None:
    src = _make_jira_source(poll_interval=60.0, lookback_minutes=15)
    assert src._lookback_minutes == 15


def test_max_results_is_clamped_to_hard_ceiling() -> None:
    """A misconfigured workflow requesting a huge page size every poll must not hit the Jira
    API with it — clamp instead of passing it through."""
    src = _make_jira_source(max_results=100_000)
    assert src._max_results == 100


# ---------------------------------------------------------------------------
# start() validation
# ---------------------------------------------------------------------------


async def test_start_requires_jql() -> None:
    from abt.watch.sources.jira import JiraPollEventSource

    trigger = TriggerConfig(type="jira", config={"watch": [{"field": "status", "to": "In Progress"}]})
    src = JiraPollEventSource(trigger, credentials={})
    with pytest.raises(ValueError, match="config.jql"):
        await src.start()


async def test_start_requires_watch() -> None:
    from abt.watch.sources.jira import JiraPollEventSource

    trigger = TriggerConfig(type="jira", config={"jql": "project = ENG"})
    src = JiraPollEventSource(trigger, credentials={})
    with pytest.raises(ValueError, match="config.watch"):
        await src.start()


# ---------------------------------------------------------------------------
# Client construction
# ---------------------------------------------------------------------------


async def test_start_requires_atlassian_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stub the optional `jira` package so this exercises the credential check, not whatever
    # ImportError happens to fire first when the extra isn't installed (e.g. in CI).
    module = types.ModuleType("jira")
    module.JIRA = object
    monkeypatch.setitem(sys.modules, "jira", module)
    src = _make_jira_source(credentials={})
    src._running = False
    with pytest.raises(ValueError, match="must include 'url'"):
        await src.start()


async def test_start_constructs_jira_client_from_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("jira")
    constructed: list[dict[str, Any]] = []

    class _JIRA:
        def __init__(self, *, server: str, basic_auth: tuple, timeout: float) -> None:
            constructed.append({"server": server, "basic_auth": basic_auth})

    module.JIRA = _JIRA
    monkeypatch.setitem(sys.modules, "jira", module)

    src = _make_jira_source(credentials={"url": "https://x.atlassian.net", "username": "u", "api_token": "t"})
    src._running = False
    await src.start()

    assert constructed == [{"server": "https://x.atlassian.net", "basic_auth": ("u", "t")}]


# ---------------------------------------------------------------------------
# build_event_source resolution
# ---------------------------------------------------------------------------


def test_build_event_source_resolves_jira_type() -> None:
    from abt.watch.sources.base import build_event_source
    from abt.watch.sources.jira import JiraPollEventSource

    trigger = TriggerConfig(
        type="jira", config={"jql": "project = ENG", "watch": [{"field": "status", "to": "In Progress"}]}
    )
    src = build_event_source(trigger, credentials={"url": "https://x.atlassian.net"})

    assert isinstance(src, JiraPollEventSource)
