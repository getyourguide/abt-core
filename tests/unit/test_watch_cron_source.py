"""CronSchedule parsing/next-fire math and CronEventSource lifecycle."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from abt.watch.models import TriggerConfig
from abt.watch.sources.base import build_event_source
from abt.watch.sources.cron import CronEventSource, CronSchedule


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


class TestCronScheduleParsing:
    def test_rejects_wrong_field_count(self) -> None:
        with pytest.raises(ValueError, match="5 space-separated fields"):
            CronSchedule("* * * *")

    def test_rejects_out_of_range_value(self) -> None:
        with pytest.raises(ValueError, match="out of range"):
            CronSchedule("60 * * * *")

    def test_accepts_sunday_alias_7(self) -> None:
        sched = CronSchedule("0 0 * * 7")
        assert 0 in sched._weekdays
        assert 7 not in sched._weekdays

    def test_rejects_zero_step(self) -> None:
        with pytest.raises(ValueError, match="step must be a positive integer"):
            CronSchedule("*/0 * * * *")

    def test_rejects_negative_step(self) -> None:
        with pytest.raises(ValueError, match="step must be a positive integer"):
            CronSchedule("*/-5 * * * *")

    def test_rejects_range_start_greater_than_end(self) -> None:
        with pytest.raises(ValueError, match="range start .* > end"):
            CronSchedule("10-5 * * * *")

    def test_single_value_with_step_expands_to_hi(self) -> None:
        # "1/15" is standard cron for "starting at 1, every 15" — NOT just minute 1.
        sched = CronSchedule("1/15 * * * *")
        assert sched._minutes == {1, 16, 31, 46}

    def test_single_value_with_step_out_of_range_rejected(self) -> None:
        with pytest.raises(ValueError, match="out of range"):
            CronSchedule("70/15 * * * *")

    def test_rejects_non_numeric_value(self) -> None:
        with pytest.raises(ValueError, match="invalid value 'foo'"):
            CronSchedule("foo * * * *")

    def test_rejects_non_numeric_range_endpoint(self) -> None:
        with pytest.raises(ValueError, match="invalid value 'a-5'"):
            CronSchedule("a-5 * * * *")


class TestCronScheduleNextFire:
    def test_wildcard_fires_next_minute(self) -> None:
        sched = CronSchedule("* * * * *")
        assert sched.next_fire_after(_utc(2026, 1, 1, 10, 30, 15)) == _utc(2026, 1, 1, 10, 31)

    def test_specific_hour_minute_rolls_to_next_day(self) -> None:
        sched = CronSchedule("30 9 * * *")
        assert sched.next_fire_after(_utc(2026, 1, 1, 10, 0)) == _utc(2026, 1, 2, 9, 30)

    def test_step_field(self) -> None:
        sched = CronSchedule("*/15 * * * *")
        fire = sched.next_fire_after(_utc(2026, 1, 1, 10, 1))
        assert fire.minute == 15

    def test_weekday_range_skips_weekend(self) -> None:
        sched = CronSchedule("0 9 * * 1-5")
        fire = sched.next_fire_after(_utc(2026, 1, 3, 9, 0))  # Saturday
        assert fire.isoweekday() == 1  # next Monday
        assert fire == _utc(2026, 1, 5, 9, 0)

    def test_dom_and_dow_both_restricted_is_or(self) -> None:
        # "1st of month OR every Monday" — dow-only match should fire even
        # when day-of-month doesn't, per standard cron OR semantics.
        sched = CronSchedule("0 0 1 * 1")
        fire = sched.next_fire_after(_utc(2026, 1, 2))  # Friday, Jan 2nd
        assert fire.isoweekday() == 1
        assert fire.day != 1

    @pytest.mark.parametrize(
        ("expression", "after", "expected"),
        [
            # "a-a" is a one-value range, not a wildcard.
            ("5-5 * * * *", (2026, 1, 1, 12, 10), (2026, 1, 1, 13, 5)),
            ("0 0-0 * * *", (2024, 11, 7, 9, 12), (2024, 11, 8, 0, 0)),
            ("0 0 31-31 * *", (2024, 2, 28, 0, 0), (2024, 3, 31, 0, 0)),
            ("0 0 1 6-6 *", (2026, 1, 1, 0, 0), (2026, 6, 1, 0, 0)),
            ("0 0 * * 6-6", (2026, 1, 1, 0, 0), (2026, 1, 3, 0, 0)),
            # "a/n" runs from a to the field maximum, even when a + n overshoots it.
            ("0 23/4 * * *", (2026, 1, 1, 12, 0), (2026, 1, 1, 23, 0)),
            ("0 0 1 12/2 *", (2026, 1, 1, 0, 0), (2026, 12, 1, 0, 0)),
            # weekday steps reach Sunday (7).
            ("0 0 * * 1/3", (2026, 1, 1, 0, 0), (2026, 1, 4, 0, 0)),
            ("0 0 * * 5/2", (2026, 1, 8, 0, 0), (2026, 1, 9, 0, 0)),
        ],
    )
    def test_field_syntax_follows_abt_parser(
        self, expression: str, after: tuple[int, ...], expected: tuple[int, ...]
    ) -> None:
        assert CronSchedule(expression).next_fire_after(_utc(*after)) == _utc(*expected)

    def test_full_week_weekday_with_restricted_dom_fires_daily(self) -> None:
        # A weekday field spanning 1-7 plus a day-of-month ORs to "every day".
        sched = CronSchedule("0 0 15 * 1-7")
        assert sched.next_fire_after(_utc(2026, 1, 2)) == _utc(2026, 1, 3)

    def test_impossible_dom_still_fires_on_weekday(self) -> None:
        # "31 Feb OR Monday": the day-of-month never occurs, the weekday alone drives the schedule.
        sched = CronSchedule("0 0 31 2 1")
        assert sched.next_fire_after(_utc(2026, 1, 15)) == _utc(2026, 2, 2)

    def test_impossible_date_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="No matching fire time"):
            CronSchedule("0 0 31 2 *").next_fire_after(_utc(2026, 1, 1))

    def test_annual_schedule_resolves_without_minute_scan(self) -> None:
        assert CronSchedule("0 0 1 1 *").next_fire_after(_utc(2026, 1, 1)) == _utc(2027, 1, 1)


class TestCronEventSource:
    def test_requires_schedule_config(self) -> None:
        with pytest.raises(ValueError, match="config.schedule"):
            CronEventSource(TriggerConfig(type="cron", config={}))

    async def test_stream_yields_scheduled_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("abt.watch.sources.cron.asyncio.sleep", AsyncMock())
        trigger = TriggerConfig(name="every_minute", type="cron", config={"schedule": "* * * * *"})
        source = CronEventSource(trigger)
        await source.start()

        stream = source.stream()
        event = await anext(stream)
        await stream.aclose()

        assert event.source_type == "cron"
        assert event.event_type == "scheduled"
        assert event.scope_id == "every_minute"
        assert event.raw["schedule"] == "* * * * *"

    async def test_successive_ticks_get_distinct_event_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Cron never sets thread_id, so without a distinct event_id per tick,
        WatchRunner's dedup key would be identical every tick — a cooldown
        longer than the schedule interval would then only ever fire once.

        asyncio.sleep is mocked out (no real waiting), so datetime.now() must be
        faked too to advance wall-clock between ticks — otherwise both calls to
        next_fire_after() see the same "now" and legitimately compute the same
        next-minute boundary, which isn't the bug this test targets.
        """
        monkeypatch.setattr("abt.watch.sources.cron.asyncio.sleep", AsyncMock())

        real_datetime = datetime
        ticks = iter([real_datetime(2024, 1, 1, 0, 0, 30, tzinfo=UTC), real_datetime(2024, 1, 1, 0, 1, 30, tzinfo=UTC)])

        class _FakeDatetime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return next(ticks)

        monkeypatch.setattr("abt.watch.sources.cron.datetime", _FakeDatetime)

        source = CronEventSource(TriggerConfig(type="cron", config={"schedule": "* * * * *"}))
        await source.start()

        stream = source.stream()
        first = await anext(stream)
        second = await anext(stream)
        await stream.aclose()

        assert first.event_id is not None
        assert first.event_id != second.event_id

    async def test_stop_before_iteration_ends_stream_immediately(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("abt.watch.sources.cron.asyncio.sleep", AsyncMock())
        source = CronEventSource(TriggerConfig(type="cron", config={"schedule": "* * * * *"}))
        await source.start()
        await source.stop()

        with pytest.raises(StopAsyncIteration):
            await anext(source.stream())


class TestBuildEventSourceCron:
    def test_dispatches_to_cron_source(self) -> None:
        trigger = TriggerConfig(type="cron", config={"schedule": "0 * * * *"})
        source = build_event_source(trigger)
        assert isinstance(source, CronEventSource)

    def test_unknown_type_error_mentions_cron(self) -> None:
        with pytest.raises(ValueError, match="slack, github, cron"):
            build_event_source(TriggerConfig(type="carrier-pigeon"))
