"""Cron event source — fires on a schedule. No external API, no credentials."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from croniter import CroniterBadDateError, croniter

from abt.log import get_logger
from abt.watch.models import TriggerConfig, TriggerEvent

logger = get_logger(__name__)


def _parse_field(field: str, lo: int, hi: int) -> set[int]:
    """Parse one cron field: ``*``, ``a``, ``a-b``, ``a,b``, ``*/n``, ``a-b/n``, ``a/n``."""
    values: set[int] = set()
    for part in field.split(","):
        has_step = "/" in part
        step = 1
        if has_step:
            part, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError as exc:
                raise ValueError(f"cron field {field!r}: invalid step {step_s!r}") from exc
            if step <= 0:
                raise ValueError(f"cron field {field!r}: step must be a positive integer, got {step_s!r}")
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            start_s, end_s = part.split("-", 1)
            try:
                start, end = int(start_s), int(end_s)
            except ValueError as exc:
                raise ValueError(f"cron field {field!r}: invalid value {part!r}") from exc
            if start > end:
                raise ValueError(f"cron field {field!r}: range start {start} > end {end}")
        else:
            try:
                start = int(part)
            except ValueError as exc:
                raise ValueError(f"cron field {field!r}: invalid value {part!r}") from exc
            # "a/n" (no explicit range) means start..hi step n, per standard cron —
            # a bare "a" (no step) means exactly that one value.
            end = hi if has_step else start
        if not (lo <= start <= hi) or not (lo <= end <= hi):
            raise ValueError(f"cron field {field!r}: value(s) out of range [{lo}, {hi}]")
        values.update(range(start, end + 1, step))
    return values


def _expand(values: set[int]) -> str:
    return ",".join(str(v) for v in sorted(values))


class CronSchedule:
    """Parsed 5-field cron expression (minute hour day month weekday), evaluated in UTC."""

    def __init__(self, expression: str) -> None:
        fields = expression.split()
        if len(fields) != 5:
            raise ValueError(
                f"Cron expression must have 5 space-separated fields (minute hour day month weekday), "
                f"got {expression!r}"
            )
        minute, hour, day, month, weekday = fields
        self._minutes = _parse_field(minute, 0, 59)
        self._hours = _parse_field(hour, 0, 23)
        self._days = _parse_field(day, 1, 31)
        self._months = _parse_field(month, 1, 12)
        # cron allows both 0 and 7 for Sunday
        self._weekdays = {0 if v == 7 else v for v in _parse_field(weekday, 0, 7)}
        # croniter gets the values validated above, not the raw text: it reads "a-a" as "*" and
        # stops "a/n" at a step boundary below the field maximum. A "*" stays literal so croniter
        # still sees the field as unrestricted.
        mi, ho, mo = (_expand(v) for v in (self._minutes, self._hours, self._months))
        dom = "*" if day == "*" else _expand(self._days)
        dow = "*" if weekday == "*" else _expand(self._weekdays)
        # croniter's own day-of-month/day-of-week OR drops the day-of-month when the weekday field
        # spans the whole week and fails when the day-of-month never occurs (e.g. "31 2"), so the
        # OR is applied here: one croniter per restricted day field, earliest fire wins.
        if dom != "*" and dow != "*":
            self._expressions = [f"{mi} {ho} {dom} {mo} *", f"{mi} {ho} * {mo} {dow}"]
        else:
            self._expressions = [f"{mi} {ho} {dom} {mo} {dow}"]

    def next_fire_after(self, after: datetime) -> datetime:
        """Smallest whole-minute UTC datetime strictly after *after* matching this schedule.

        Field validation above stays in-house so error messages and the accepted syntax
        remain abt's contract. The scheduling math is delegated to croniter, which does not
        scan minute by minute.
        """
        fires: list[datetime] = []
        for expression in self._expressions:
            try:
                fires.append(croniter(expression, after).get_next(datetime))
            except CroniterBadDateError:
                continue
        if not fires:
            raise ValueError("No matching fire time found within 4 years — check the cron expression")
        return min(fires)


class CronEventSource:
    """Fires a ``TriggerEvent`` on a cron schedule. Stateless — no polling, no credentials."""

    def __init__(self, trigger: TriggerConfig, *, credentials: dict[str, Any] | None = None) -> None:
        self._name = trigger.name
        expression = str(trigger.config.get("schedule", "")).strip()
        if not expression:
            raise ValueError("Cron trigger requires config.schedule (5-field cron expression, evaluated in UTC)")
        self._expression = expression
        self._schedule = CronSchedule(expression)
        self._running = False

    async def start(self) -> None:
        self._running = True
        logger.info("Cron event source started: schedule=%r", self._expression)

    async def stop(self) -> None:
        self._running = False
        logger.info("Cron event source stopped")

    async def stream(self) -> AsyncIterator[TriggerEvent]:
        while self._running:
            now = datetime.now(UTC)
            fire_at = self._schedule.next_fire_after(now)
            await asyncio.sleep((fire_at - now).total_seconds())

            if not self._running:
                break

            yield TriggerEvent(
                source_type="cron",
                event_type="scheduled",
                scope_id=self._name or self._expression,
                raw={"schedule": self._expression, "fire_time": fire_at.isoformat()},
                timestamp=fire_at.timestamp(),
                # Without this, every tick shares the same dedup key (thread_id is
                # unset for cron) and only the first tick within cooldown_seconds
                # would ever fire.
                event_id=fire_at.isoformat(),
            )
