"""CronSchedule.next_fire_after against an independent reference.

The schedule hands the scheduling math to croniter, which reads some valid syntax differently from
abt's parser (``a-a`` as ``*``, ``a/n`` stopping below the field maximum, a full-week weekday field
dropping the day-of-month). The reference below uses only the values abt's own parser accepted and
plain calendar arithmetic, so a croniter upgrade or a change to how fields are passed to it fails here.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta

import pytest

from abt.watch.sources.cron import CronSchedule

# Longest gap between matches for a valid schedule: a 29 Feb that skips a non-leap century (2096 -> 2104).
_HORIZON_DAYS = 9 * 366

_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _reference_next(expression: str, after: datetime) -> datetime | None:
    """Earliest whole-minute fire strictly after *after*, walking day by day; ``None`` if none exists."""
    schedule = CronSchedule(expression)
    dom_text, weekday_text = expression.split()[2], expression.split()[4]
    dom_restricted, dow_restricted = dom_text != "*", weekday_text != "*"
    start = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
    times = [(h, m) for h in sorted(schedule._hours) for m in sorted(schedule._minutes)]
    for offset in range(_HORIZON_DAYS):
        day: date = start.date() + timedelta(days=offset)
        if day.month not in schedule._months:
            continue
        dom_match = day.day in schedule._days
        dow_match = (day.isoweekday() % 7) in schedule._weekdays
        if dom_restricted and dow_restricted:
            matches = dom_match or dow_match
        elif dom_restricted:
            matches = dom_match
        elif dow_restricted:
            matches = dow_match
        else:
            matches = True
        if not matches:
            continue
        for hour, minute in times:
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)
            if candidate >= start:
                return candidate
    return None


def _assert_same_as_reference(expression: str, after: datetime) -> None:
    expected = _reference_next(expression, after)
    schedule = CronSchedule(expression)
    if expected is None:
        with pytest.raises(ValueError, match="No matching fire time"):
            schedule.next_fire_after(after)
        return
    assert schedule.next_fire_after(after) == expected, f"{expression!r} after {after.isoformat()}"


def _random_part(rng: random.Random, lo: int, hi: int) -> str:
    a = rng.randint(lo, hi)
    b = rng.randint(a, hi)
    step = rng.randint(1, max(1, hi // 2))
    return rng.choice(
        [
            "*",
            str(a),
            f"{a}-{b}",
            f"{a}-{a}",
            f"*/{step}",
            f"{a}-{b}/{step}",
            f"{a}/{step}",
            f"{hi}/{step}",
            f"{max(lo, hi - 1)}/{step}",
        ]
    )


def _random_field(rng: random.Random, lo: int, hi: int) -> str:
    return ",".join(_random_part(rng, lo, hi) for _ in range(rng.choice([1, 1, 1, 2, 3])))


def _random_times(rng: random.Random, count: int) -> list[datetime]:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    return [base + timedelta(minutes=rng.randint(0, 60 * 24 * 800), seconds=rng.randint(0, 59)) for _ in range(count)]


@pytest.mark.parametrize("seed", range(6))
def test_random_expressions_match_reference(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(60):
        expression = " ".join(_random_field(rng, lo, hi) for lo, hi in _FIELD_RANGES)
        for after in _random_times(rng, 3):
            _assert_same_as_reference(expression, after)


def _field_forms(lo: int, hi: int) -> list[str]:
    forms = ["*"]
    forms += [str(a) for a in range(lo, hi + 1)]
    forms += [f"*/{n}" for n in range(1, hi + 1)]
    for a in range(lo, hi + 1):
        forms += [f"{a}/{n}" for n in range(1, hi + 1)]
        for b in range(a, hi + 1):
            forms.append(f"{a}-{b}")
            forms += [f"{a}-{b}/{n}" for n in (1, 2, 3, hi)]
    return forms


@pytest.mark.parametrize("position", range(5), ids=["minute", "hour", "day", "month", "weekday"])
def test_every_single_field_form_matches_reference(position: int) -> None:
    lo, hi = _FIELD_RANGES[position]
    after = datetime(2026, 10, 31, 12, 34, 56, tzinfo=UTC)
    for form in _field_forms(lo, hi):
        fields = ["*"] * 5
        fields[position] = form
        _assert_same_as_reference(" ".join(fields), after)


@pytest.mark.parametrize(
    "expression",
    ["0 0 15 * 1-7", "0 0 15 * 0-6", "0 0 15 * 0-7", "0 0 31 2 1", "0 0 29 2 1", "0 0 1,15 * 1/6", "0 12 */9 */5 */2"],
)
def test_day_of_month_or_weekday_matches_reference(expression: str) -> None:
    for after in _random_times(random.Random(7), 40):
        _assert_same_as_reference(expression, after)


@pytest.mark.parametrize(
    ("expression", "after", "expected"),
    [
        # Strictly after: a fire minute that equals *after* is skipped.
        ("30 9 * * *", datetime(2026, 1, 1, 9, 30, tzinfo=UTC), datetime(2026, 1, 2, 9, 30, tzinfo=UTC)),
        # Seconds and microseconds never round up into the next fire.
        ("* * * * *", datetime(2026, 1, 1, 12, 10, 59, 999999, tzinfo=UTC), datetime(2026, 1, 1, 12, 11, tzinfo=UTC)),
        ("* * * * *", datetime(2026, 1, 1, 12, 10, 0, 1, tzinfo=UTC), datetime(2026, 1, 1, 12, 11, tzinfo=UTC)),
        # Year and month rollover.
        ("59 23 31 12 *", datetime(2026, 12, 31, 23, 59, tzinfo=UTC), datetime(2027, 12, 31, 23, 59, tzinfo=UTC)),
        ("0 0 1 * *", datetime(2026, 12, 31, 23, 59, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
        # 29 Feb across a non-leap century resolves to the next leap year instead of failing.
        ("0 0 29 2 *", datetime(2096, 3, 1, tzinfo=UTC), datetime(2104, 2, 29, tzinfo=UTC)),
        ("0 0 29 2 *", datetime(2023, 3, 1, tzinfo=UTC), datetime(2024, 2, 29, tzinfo=UTC)),
        # Sunday is 0 or 7.
        ("0 0 * * 7", datetime(2026, 11, 1, 0, 1, tzinfo=UTC), datetime(2026, 11, 8, tzinfo=UTC)),
    ],
)
def test_boundaries(expression: str, after: datetime, expected: datetime) -> None:
    assert CronSchedule(expression).next_fire_after(after) == expected


def test_result_is_utc_aware() -> None:
    fire = CronSchedule("0 9 * * *").next_fire_after(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    assert fire.tzinfo is not None
    assert fire.utcoffset() == timedelta(0)
