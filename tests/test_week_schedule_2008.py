"""Issues #2004/#2008: a Home Assistant weekly schedule read a week ahead (the pure half of week_schedule.py)."""

from __future__ import annotations

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor.week_schedule import WEEKDAYS, Week, week_from_response

CHICAGO = ZoneInfo("America/Chicago")
KOLKATA = ZoneInfo("Asia/Kolkata")
LORD_HOWE = ZoneInfo("Australia/Lord_Howe")  # the clocks move by half an hour

WORKDAYS = WEEKDAYS[:5]


def _week(**days) -> Week:
    raw = {name: [{"from": a, "to": b} for a, b in days.get(name, [])] for name in WEEKDAYS}
    week = week_from_response(raw)
    assert week is not None
    return week


def _reporter_week() -> Week:
    """Issue #2008's own example: one awake block a day."""
    return _week(
        **{d: [("06:30:00", "21:30:00")] for d in ("monday", "tuesday", "wednesday", "thursday")},
        friday=[("06:30:00", "21:45:00")],
        saturday=[("07:15:00", "21:45:00")],
        sunday=[("07:15:00", "21:30:00")],
    )


def _span(block):
    return block.start.strftime("%a %H:%M"), block.end.strftime("%a %H:%M")


@pytest.mark.parametrize("tz", [CHICAGO, KOLKATA])
def test_each_day_has_its_own_times(tz):
    # 2026-12-21 is a Monday
    blocks = _reporter_week().blocks(datetime(2026, 12, 21, tzinfo=tz), datetime(2026, 12, 28, tzinfo=tz))
    assert [_span(b) for b in blocks] == [
        ("Mon 06:30", "Mon 21:30"),
        ("Tue 06:30", "Tue 21:30"),
        ("Wed 06:30", "Wed 21:30"),
        ("Thu 06:30", "Thu 21:30"),
        ("Fri 06:30", "Fri 21:45"),
        ("Sat 07:15", "Sat 21:45"),
        ("Sun 07:15", "Sun 21:30"),
    ]


@pytest.mark.parametrize("midnight", [time.max, "24:00:00", "24:00", "23:59:59.999999"])
def test_a_block_continued_after_midnight_is_one_block(midnight):
    week = _week(saturday=[("09:00", midnight)], sunday=[(time(0, 0), "00:45")])
    block = week.block_at(datetime(2026, 12, 27, 0, 10, tzinfo=CHICAGO))
    assert _span(block) == ("Sat 09:00", "Sun 00:45")
    assert len(week.blocks(datetime(2026, 12, 26, tzinfo=CHICAGO), datetime(2026, 12, 28, tzinfo=CHICAGO))) == 1


def test_a_block_ending_a_second_before_midnight_is_not_joined():
    week = _week(saturday=[("09:00", "23:59:59")], sunday=[("00:00", "00:45")])
    assert len(week.blocks(datetime(2026, 12, 26, tzinfo=CHICAGO), datetime(2026, 12, 28, tzinfo=CHICAGO))) == 2


def test_sunday_night_joins_monday():
    week = _week(sunday=[("20:00", "24:00")], monday=[("00:00", "02:00")])
    assert _span(week.block_at(datetime(2026, 12, 28, 1, 0, tzinfo=CHICAGO))) == ("Sun 20:00", "Mon 02:00")


def test_start_is_on_and_end_is_off():
    week = _reporter_week()
    assert not week.is_on(datetime(2026, 12, 21, 6, 29, 59, tzinfo=CHICAGO))
    assert week.is_on(datetime(2026, 12, 21, 6, 30, tzinfo=CHICAGO))
    assert week.is_on(datetime(2026, 12, 21, 21, 29, 59, tzinfo=CHICAGO))
    assert not week.is_on(datetime(2026, 12, 21, 21, 30, tzinfo=CHICAGO))


def test_next_change_walks_the_week():
    week = _reporter_week()
    at = datetime(2026, 12, 25, 12, 0, tzinfo=CHICAGO)  # Friday noon
    seen = []
    for _ in range(4):
        at = week.next_change(at)
        seen.append(at.strftime("%a %H:%M"))
    assert seen == ["Fri 21:45", "Sat 07:15", "Sat 21:45", "Sun 07:15"]


def test_one_block_a_week_looks_a_full_week_ahead():
    week = _week(wednesday=[("10:00", "11:00")])
    assert week.next_change(datetime(2026, 12, 23, 11, 0, tzinfo=CHICAGO)) == datetime(
        2026, 12, 30, 10, 0, tzinfo=CHICAGO
    )


def test_empty_and_always_on_never_change():
    now = datetime(2026, 12, 23, 12, 0, tzinfo=CHICAGO)
    assert _week().is_empty and _week().next_change(now) is None and not _week().is_on(now)
    always = _week(**dict.fromkeys(WEEKDAYS, [("00:00", "12:00"), ("12:00", "24:00")]))
    assert always.is_on(now) and always.next_change(now) is None


def test_clocks_forward_keeps_wall_clock_and_skips_the_missing_hour():
    # Chicago, Sunday 2027-03-14: 02:00 becomes 03:00
    noon = datetime(2027, 3, 14, 12, 0, tzinfo=CHICAGO)
    kept = _week(sunday=[("06:30", "21:30")]).block_at(noon)
    assert (kept.start.hour, kept.start.minute, kept.start.utcoffset().total_seconds()) == (6, 30, -5 * 3600)
    late = _week(sunday=[("02:30", "13:00")]).block_at(noon)
    assert late.start.astimezone(UTC) == datetime(2027, 3, 14, 8, 0, tzinfo=UTC)  # the jump, shown as 03:00
    gone = _week(sunday=[("02:10", "02:50")])
    assert gone.blocks(datetime(2027, 3, 14, tzinfo=CHICAGO), datetime(2027, 3, 15, tzinfo=CHICAGO)) == []


def test_clocks_forward_at_midnight_still_joins_the_days():
    # Havana jumps at 00:00: Sunday has no 00:00, and a night-owl block must stay one block
    havana = ZoneInfo("America/Havana")
    week = _week(saturday=[("09:00", "24:00")], sunday=[("00:00", "01:30")])
    block = week.block_at(datetime(2027, 3, 13, 22, 0, tzinfo=havana))
    assert _span(block) == ("Sat 09:00", "Sun 01:30")


def test_clocks_back_repeated_time_is_the_first_one():
    # Chicago, Sunday 2026-11-01: 01:00-02:00 happens twice
    block = _week(sunday=[("01:30", "08:00")]).block_at(datetime(2026, 11, 1, 7, 0, tzinfo=CHICAGO))
    assert block.start.astimezone(UTC) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    assert (block.end.astimezone(UTC) - block.start.astimezone(UTC)).total_seconds() == 7.5 * 3600


def test_half_hour_clock_change():
    # Lord Howe, Sunday 2026-10-04: 02:00 becomes 02:30
    block = _week(sunday=[("02:10", "08:00")]).block_at(datetime(2026, 10, 4, 7, 0, tzinfo=LORD_HOWE))
    assert (block.start.hour, block.start.minute) == (2, 30)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        {},
        {"name": "x"},
        {"monday": "06:30"},
        {"monday": ["06:30"]},
        {"monday": [{"from": "06:30"}]},
        {"monday": [{"from": "nope", "to": "08:00"}]},
        {"monday": [{"from": "08:00", "to": "06:30"}]},
        {"monday": [{"from": 6, "to": 8}]},
    ],
)
def test_malformed_is_none(raw):
    assert week_from_response(raw) is None


def test_missing_weekdays_are_empty_and_extra_data_is_ignored():
    week = week_from_response({"monday": [{"from": "06:30", "to": "08:00", "data": {"t": 70}}]})
    assert week is not None and week.has_block_on(datetime(2026, 12, 21).date())
    assert not week.has_block_on(datetime(2026, 12, 22).date())


def test_naive_times_are_refused():
    with pytest.raises(ValueError):
        _reporter_week().blocks(datetime(2026, 12, 21), datetime(2026, 12, 22))
