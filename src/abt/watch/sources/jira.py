"""Jira event source — polls JQL for issues matching any of a configured set of watch conditions."""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from abt.integrations.atlassian.client import jira_client
from abt.log import get_logger
from abt.watch.models import TriggerConfig, TriggerEvent
from abt.watch.sources._backoff import capped_exponential_backoff

logger = get_logger(__name__)

_ORDER_BY_RE = re.compile(r"\s+order\s+by\s+.*$", re.IGNORECASE)
_DEFAULT_MAX_RESULTS = 50
_HARD_MAX_RESULTS = 100
#: Upper bound on issues fetched (across pages) per poll — a catch-up window after a long
#: outage can match many issues; past this the remainder is picked up by the next poll.
_MAX_ISSUES_PER_POLL = 1000
#: Safety margin on top of the lookback window before a dedup entry is pruned — an entry can
#: never be re-matched once it falls outside the JQL window, so this only bounds
#: memory over a long-running watch process; it never causes a missed or duplicate fire.
_PRUNE_MARGIN = 2.0


@dataclass(frozen=True)
class _Watch:
    """One ``config.watch`` entry: either a field change, or a newly created issue."""

    kind: str  # "change" | "created"
    field: str | None = None  # set when kind == "change"
    to: str | None = None  # optional, kind == "change" only — omitted means "any change"


def _strip_order_by(jql: str) -> str:
    return _ORDER_BY_RE.sub("", jql).strip()


def _parse_watches(raw: Any) -> list[_Watch]:
    """Parse ``config.watch`` into a list of distinct :class:`_Watch` entries.

    ``{field: assignee}`` fires on any change to that field (e.g. any reassignment);
    ``{field: status, to: "Done"}`` requires the new value match — compared case-insensitively
    (see :meth:`JiraPollEventSource._matched_changes`), matching Jira's own case-insensitive JQL
    matching, so `to: "done"` behaves the same as `to: "Done"` instead of silently never matching
    on a casing difference; ``{created: true}`` fires once per newly created issue, not a field
    change at all.

    Exact-duplicate entries are dropped (order-preserving) — a repeated config entry would
    otherwise double-fire for the same match, since each watch gets its own dedup slot.
    """
    if raw is None:
        entries: list[Any] = []
    elif isinstance(raw, dict):
        entries = [raw]  # a lone mapping instead of a one-item list is an easy YAML mistake
    elif isinstance(raw, list):
        entries = raw
    else:
        raise ValueError(f"config.watch must be a list of watch entries, got {type(raw).__name__}")

    watches: list[_Watch] = []
    seen: set[_Watch] = set()
    for raw_entry in entries:
        if raw_entry is None:
            continue
        if not isinstance(raw_entry, dict):
            raise ValueError(
                f"config.watch entries must be mappings (e.g. {{field: status, to: Done}}), got {raw_entry!r}"
            )
        entry = raw_entry
        if entry.get("created"):
            watch = _Watch(kind="created")
        else:
            field = str(entry.get("field", "") or "").strip()
            if not field:
                continue
            to = entry.get("to")
            to_str = str(to).strip() if to not in (None, "") else None
            watch = _Watch(kind="change", field=field, to=to_str)
        if watch not in seen:
            seen.add(watch)
            watches.append(watch)
    return watches


class JiraPollEventSource:
    """Polls JQL for issues matching any of ``config.watch``'s conditions.

    Dedup is keyed on the *changelog* timestamp of the matching change (or the issue's
    ``created`` timestamp for a ``created`` watch) — never on the issue's ``updated`` field,
    since a workflow's own write-back (comment + transition) bumps ``updated`` again and would
    otherwise re-fire on the ticket right after the agent finishes handling it. Once a given
    (issue, watch) match has fired, it never fires again unless that specific field changes
    again — there is no retry-until-something-happens behavior, by design.

    Watermarks, not first-poll seeding: only matches at or after the source's start time fire
    (pre-existing matches don't all fire at once), and each poll's window reaches back to the
    last *successful* poll (plus ``lookback_minutes`` of overlap for Jira indexing lag), so
    changes made while polls were failing are caught up instead of silently dropped.
    """

    def __init__(self, trigger: TriggerConfig, *, credentials: dict[str, Any] | None = None) -> None:
        self._config = trigger.config
        self._credentials = credentials or {}
        self._jql: str = _strip_order_by(str(self._config.get("jql", "") or ""))
        self._watches: list[_Watch] = _parse_watches(self._config.get("watch"))
        self._poll_interval: float = float(self._config.get("poll_interval_seconds", 60))
        default_lookback = max(2, math.ceil((self._poll_interval * 2) / 60))
        self._lookback_minutes: int = int(self._config.get("lookback_minutes", default_lookback))
        raw_max_results = int(self._config.get("max_results", _DEFAULT_MAX_RESULTS))
        self._max_results: int = max(1, min(raw_max_results, _HARD_MAX_RESULTS))
        self._running = False
        self._client: Any = None
        #: (issue_key, watch index) -> timestamp of the last-fired match (changelog entry, or
        #: the issue's `created` timestamp for a `created` watch).
        self._fired: dict[tuple[str, int], str] = {}
        #: Matches before this epoch never fire (they predate the watch).
        self._started_at: float = time.time()
        #: Start time of the last successful poll; the next window reaches back to it.
        self._last_success_at: float | None = None
        #: Set when a poll hit ``_MAX_ISSUES_PER_POLL``: the ``updated`` epoch of the last issue it
        #: processed. The next poll keeps the same window and resumes from there instead of
        #: advancing the watermark past issues it never saw.
        self._resume_updated_at: float | None = None

    async def start(self) -> None:
        if not self._jql:
            raise ValueError("Jira trigger requires config.jql")
        if not self._watches:
            raise ValueError(
                "Jira trigger requires config.watch (a non-empty list of {field, to?} or {created: true} entries)"
            )
        self._client, _url = jira_client(self._credentials, context="jira_trigger")
        self._started_at = time.time()
        self._last_success_at = None
        self._resume_updated_at = None
        self._running = True
        logger.info(
            "Jira event source started (poll): jql=%r, watch=%r, interval=%.0fs",
            self._jql,
            self._watches,
            self._poll_interval,
        )

    async def stop(self) -> None:
        self._running = False
        logger.info("Jira event source stopped")

    def _window_start(self, now: float) -> float:
        """Epoch the poll window starts at: the last successful poll (or now), minus the lookback overlap."""
        anchor = self._last_success_at if self._last_success_at is not None else now
        return min(anchor, now) - self._lookback_minutes * 60

    def _poll_jql(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        minutes = max(1, math.ceil((now - self._window_start(now)) / 60))
        clauses: list[str] = []
        for w in self._watches:
            if w.kind == "created":
                # Date fields take >= / <=, not AFTER. AFTER is only valid on CHANGED.
                # `created AFTER -10m` is a JQL syntax error and fails the whole poll,
                # so every watch on the same trigger (including status changes) goes dark.
                clauses.append(f"created >= -{minutes}m")
            elif w.to:
                escaped_to = w.to.replace('"', '\\"')
                clauses.append(f'{w.field} CHANGED TO "{escaped_to}" AFTER -{minutes}m')
            else:
                clauses.append(f"{w.field} CHANGED AFTER -{minutes}m")
        resume = ""
        if self._resume_updated_at is not None:
            # Relative minutes (ceil'd, so inclusive) avoid JQL's user-timezone date literals.
            resume_minutes = max(1, math.ceil((now - self._resume_updated_at) / 60))
            resume = f" AND updated >= -{resume_minutes}m"
        return f"({self._jql}) AND ({' OR '.join(clauses)}){resume} ORDER BY updated ASC"

    async def stream(self) -> AsyncIterator[TriggerEvent]:
        """Poll Jira and yield TriggerEvents for issues newly matching a watched condition."""
        consecutive_errors = 0
        while self._running:
            try:
                events = await self._poll_once()
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                events = []
                consecutive_errors += 1
                if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                    logger.warning(
                        "Jira poll failed for jql=%r (attempt %d)",
                        self._jql,
                        consecutive_errors,
                        exc_info=(consecutive_errors == 1),
                    )

            for ev in events:
                yield ev

            if not self._running:
                break

            await asyncio.sleep(capped_exponential_backoff(self._poll_interval, consecutive_errors))

    async def _poll_once(self) -> list[TriggerEvent]:
        poll_started = time.time()
        window_start = self._window_start(poll_started)
        jql = self._poll_jql(poll_started)
        issues, capped = await asyncio.to_thread(self._search, jql)

        results: list[TriggerEvent] = []
        for issue in issues:
            key = str(getattr(issue, "key", "") or "")
            if not key:
                continue
            for watch_index, matched_at in self._matched_changes(issue, cutoff=window_start):
                if self._parse_timestamp(matched_at) < self._started_at:
                    continue  # predates the watch — don't fire every pre-existing match at once
                dedup_key = (key, watch_index)
                if self._fired.get(dedup_key) == matched_at:
                    continue
                self._fired[dedup_key] = matched_at
                results.append(self._convert_issue(issue, watch_index, matched_at))
        if capped and issues:
            # Results are ``ORDER BY updated ASC``: everything up to the last issue's ``updated``
            # was processed. Keep the window (unprocessed issues can carry older matching
            # changes) and resume after that issue on the next poll.
            if self._last_success_at is None:
                self._last_success_at = poll_started
            last_updated = str(getattr(getattr(issues[-1], "fields", None), "updated", "") or "")
            self._resume_updated_at = self._parse_timestamp(last_updated) if last_updated else None
            logger.warning(
                "Jira poll for jql=%r hit the %d-issue cap; resuming from the last processed issue next poll",
                self._jql,
                _MAX_ISSUES_PER_POLL,
            )
        else:
            self._last_success_at = poll_started
            self._resume_updated_at = None
        self._prune_fired()
        return results

    def _prune_fired(self) -> None:
        """Drop dedup entries the JQL window can no longer re-match.

        Purely a memory bound for long-running watch processes — an entry this old can never be
        seen again (the poll JQL only looks back to the window start), so dropping it cannot
        cause a duplicate or missed fire.
        """
        now = time.time()
        cutoff = self._window_start(now) - self._lookback_minutes * 60 * (_PRUNE_MARGIN - 1)
        stale = [key for key, ts in self._fired.items() if self._parse_timestamp(ts) < cutoff]
        for key in stale:
            del self._fired[key]

    def _search(self, jql: str) -> tuple[list[Any], bool]:
        """Issues matching *jql*, paged ``max_results`` at a time; ``(issues, capped)``.

        Jira Cloud rejects ``startAt`` paging (``search_issues`` raises for ``startAt != 0``), so
        Cloud pages with ``enhanced_search_issues``' ``nextPageToken``; Server/DC pages by offset.
        ``capped`` is true when ``_MAX_ISSUES_PER_POLL`` stopped paging before the last page.
        """
        cloud = getattr(self._client, "_is_cloud", False) is True
        issues: list[Any] = []
        token: str | None = None
        while len(issues) < _MAX_ISSUES_PER_POLL:
            kwargs: dict[str, Any] = {
                "maxResults": self._max_results,
                "fields": ["summary", "status", "assignee", "created", "updated"],
                "expand": "changelog",
            }
            if cloud:
                page = self._client.enhanced_search_issues(jql, nextPageToken=token, **kwargs)
                token = getattr(page, "nextPageToken", None)
                issues.extend(page)
                if not token:
                    return issues, False
            else:
                page = list(self._client.search_issues(jql, startAt=len(issues), **kwargs))
                issues.extend(page)
                if len(page) < self._max_results:
                    return issues, False
        return issues, True

    def _matched_changes(self, issue: Any, *, cutoff: float | None = None) -> list[tuple[int, str]]:
        """Return ``[(watch_index, matched timestamp)]`` for each watch this issue matches.

        Timestamps are compared as parsed epoch floats, not raw strings — Jira can render
        changelog/created timestamps with differing UTC offsets, where lexicographic order
        doesn't always match chronological order.
        """
        matched: dict[int, str] = {}
        matched_epoch: dict[int, float] = {}
        if cutoff is None:
            cutoff = self._window_start(time.time())

        # An issue can be returned by this poll's JQL because of an unrelated `field CHANGED`
        # clause, not because it was just created — only treat `created` as a match if the
        # issue's creation time actually falls inside this poll's lookback window.
        created_at = str(getattr(getattr(issue, "fields", None), "created", "") or "")
        if created_at:
            created_epoch = self._parse_timestamp(created_at)
            if created_epoch >= cutoff:
                for watch_index, w in enumerate(self._watches):
                    if w.kind == "created":
                        matched[watch_index] = created_at
                        matched_epoch[watch_index] = created_epoch

        # Jira's expand=changelog returns the issue's FULL history, not just recent entries —
        # an issue returned via one watch's clause (e.g. assignee CHANGED) can carry an old,
        # unrelated changelog item (e.g. a status transition from months ago) that would
        # otherwise spuriously match a different watch. Only entries inside this poll's own
        # lookback window are eligible.
        histories = getattr(getattr(issue, "changelog", None), "histories", None) or []
        for history in histories:
            history_created = str(getattr(history, "created", "") or "")
            history_epoch = self._parse_timestamp(history_created)
            if history_epoch < cutoff:
                continue
            for item in getattr(history, "items", None) or []:
                item_field = str(getattr(item, "field", "") or "").casefold()
                item_to = str(getattr(item, "toString", "") or "").casefold()
                for watch_index, w in enumerate(self._watches):
                    watch_field = w.field.casefold() if w.field else w.field
                    watch_to = w.to.casefold() if w.to else None
                    if w.kind == "change" and item_field == watch_field and (watch_to is None or item_to == watch_to):
                        if history_epoch > matched_epoch.get(watch_index, -1.0):
                            matched[watch_index] = history_created
                            matched_epoch[watch_index] = history_epoch

        return list(matched.items())

    def _convert_issue(self, issue: Any, watch_index: int, matched_at: str) -> TriggerEvent:
        key = str(getattr(issue, "key", "") or "")
        w = self._watches[watch_index]
        fields = getattr(issue, "fields", None)
        summary = str(getattr(fields, "summary", "") or "")
        status = str(getattr(getattr(fields, "status", None), "name", "") or "")
        assignee = getattr(fields, "assignee", None)
        assignee_name = str(getattr(assignee, "displayName", "") or "") if assignee else None
        field_label = "created" if w.kind == "created" else w.field
        return TriggerEvent(
            source_type="jira",
            event_type="issue_created" if w.kind == "created" else f"{w.field}_changed",
            scope_id=key,
            thread_id=key,
            user_id=assignee_name,
            text=summary,
            raw={
                "key": key,
                "summary": summary,
                "status": status,
                "field": field_label,
                "to": w.to,
                "matched_at": matched_at,
            },
            timestamp=self._parse_timestamp(matched_at),
            # Matches the exact (issue, watch) dedup slot _fired already tracks —
            # two different watches firing on the same issue in the same poll
            # (e.g. status AND assignee both changed) must not collide.
            event_id=f"{watch_index}:{matched_at}",
        )

    @staticmethod
    def _parse_timestamp(raw: str) -> float:
        if not raw:
            return time.time()
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            return time.time()
