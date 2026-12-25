"""Issue #891: a time-of-use schedule takes its high-cost hours from a Schedule helper or a sensor's list."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import config_flow, entity_health, scheduler
from custom_components.climate_advisor.scheduler import Schedule, schedule_from_dict, schedule_to_dict
from custom_components.climate_advisor.tou_hours import (
    async_read_hours,
    keep_start,
    periods_from_attribute,
    read_periods,
)
from custom_components.climate_advisor.week_schedule import Week

TZ = ZoneInfo("Europe/Madrid")
TYPED = Schedule("p", "Peak", ("all",), "16:00", "21:00", "high", during_period="lower")


def at(hour: int, minute: int = 0, day: int = 28) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def item(start: datetime, end: datetime) -> dict[str, str]:
    return {"start": start.isoformat(), "end": end.isoformat()}


def listed(*spans):
    return periods_from_attribute([item(a, b) for a, b in spans], TZ)


def found(periods) -> list[tuple[datetime, datetime]]:
    return [(b.start, b.end) for b in periods.blocks(at(0), at(0) + timedelta(days=3))]


# ---- the list ----


def test_hourly_prices_become_whole_periods_and_a_lone_spike_is_skipped():
    slots = [(at(h), at(h + 1)) for h in (10, 11, 12)] + [(at(18), at(19)), (at(19, 30), at(20)), (at(23), at(23, 15))]
    assert found(listed(*reversed(slots))) == [(at(10), at(13)), (at(18), at(20))]


def test_periods_more_than_half_an_hour_apart_stay_apart():
    assert len(found(listed((at(10), at(11)), (at(11, 31), at(12, 30))))) == 2


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-28T09:00:00Z", "2026-12-28T13:00:00+00:00"),
        ("2026-12-28 10:00:00", "2026-12-28T14:00"),  # no time zone: the household's clock
        (datetime(2026, 12, 28, 10), datetime(2026, 12, 28, 13, tzinfo=UTC)),
    ],
)
def test_times_are_read_as_written(start, end):
    assert found(periods_from_attribute([{"start": start, "end": end}], TZ)) == [(at(10), at(14))]


def test_an_all_day_calendar_event_is_the_whole_day():
    whole = periods_from_attribute([{"start": "2026-12-28", "end": "2026-12-29"}], TZ)
    assert found(whole) == [(at(0), at(0, day=29))]


def test_an_empty_list_is_readable_and_means_nothing_is_expensive():
    empty = periods_from_attribute([], TZ)
    assert empty is not None and found(empty) == []


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "[]",
        5,
        {},
        [1],
        [{"start": "2026-12-28T10:00:00"}],
        [{"start": "soon", "end": "later"}],
        [{"start": 1, "end": 2}],
        [item(at(14), at(10))],
        [item(at(10), at(14)), {"start": "bad", "end": "bad"}],  # never half a day of hours
        [{"start": "0001-01-01T00:00:00+14:00", "end": "2026-12-28T10:00:00"}],
    ],
)
def test_anything_else_is_unreadable(raw):
    assert periods_from_attribute(raw, TZ) is None


def test_the_running_period_keeps_its_start_when_the_source_drops_past_hours():
    old, new = listed((at(10), at(14)), (at(18), at(20))), listed((at(12), at(15)), (at(18, 30), at(20)))
    assert found(keep_start(new, old, at(12, 5))) == [(at(10), at(15)), (at(18, 30), at(20))]
    assert keep_start(new, old, at(16)) == new
    assert keep_start(None, old, at(12)) is None and keep_start(new, None, at(12)) == new


# ---- the schedule ----


def test_the_entity_is_stored_only_when_set_and_its_hours_never():
    raw = schedule_to_dict(TYPED)
    assert "hours_entity" not in raw and "hours" not in raw
    followed = replace(TYPED, hours_entity="sensor.high_cost", hours=listed())
    assert schedule_to_dict(followed) == {**raw, "hours_entity": "sensor.high_cost"}
    assert schedule_from_dict({**raw, "hours_entity": "sensor.high_cost", "hours": "x"}) == replace(
        TYPED, hours_entity="sensor.high_cost"
    )
    assert schedule_from_dict({**raw, "hours_entity": 7}).hours_entity is None


SOURCES = {
    "sensor": listed((at(10), at(14)), (at(18), at(22))),
    "helper": Week(tuple(((36000, 50400), (64800, 79200)) for _ in range(7))),
}


@pytest.mark.parametrize("hours", SOURCES.values(), ids=SOURCES)
def test_every_reader_follows_the_listed_hours(hours):
    s = replace(TYPED, hours_entity="x", hours=hours)
    assert [scheduler.is_schedule_active_at(s, at(h)) for h in (9, 10, 13, 14, 17, 18, 21, 22)] == [
        False, True, True, False, False, True, True, False,
    ]  # fmt: skip
    assert scheduler.resolve_active_schedules([s], at(11)).schedule_end == at(14)
    peak = scheduler.peak_at([s], at(19))
    assert (peak.start, peak.end) == (at(18), at(22))
    ahead = scheduler.peak_windows([s], at(8), timedelta(hours=15))
    assert [(p.start, p.end) for p in ahead] == [(at(10), at(14)), (at(18), at(22))]
    assert scheduler.peak_edges([s], at(8), timedelta(hours=15)) == (at(10), at(14), at(18), at(22))
    assert scheduler._next_window_within(s, at(8), timedelta(hours=4)) == (at(10), at(14))
    assert scheduler._next_window_within(s, at(11), timedelta(hours=4)) is None  # under way, the next is too far
    assert scheduler.has_window_from(s, at(10)) and not scheduler.has_window_from(s, at(16))


def test_the_typed_hours_apply_while_the_entity_gives_none():
    s = replace(TYPED, hours_entity="sensor.high_cost", hours=None)
    assert scheduler.is_schedule_active_at(s, at(17)) and not scheduler.is_schedule_active_at(s, at(11))
    assert scheduler.has_window_from(s, at(16)) and not scheduler.has_window_from(s, at(10))


def test_the_away_split_uses_the_length_of_the_listed_period():
    config = {"setback_heat": 60.0, "setback_cool": 80.0, "comfort_heat": 68.0, "comfort_cool": 76.0}
    model = {"k_passive": -0.02, "k_active_heat": 5.0, "confidence": "high", "confidence_k_passive": "high"}

    def split(end: datetime, now: datetime):
        s = replace(TYPED, hours_entity="x", hours=listed((at(10), end)))
        return scheduler.resolve_tou_away_vacation_phase([s], now, 60.0, 40.0, "heat", model, config, "away")

    for now in (at(9, 50), at(11)):
        short, long = split(at(12), now), split(at(22), now)
        assert short.schedule_start == long.schedule_start == at(10)
        assert (short.window_end, long.window_end) == (at(12), at(22))
        assert long.expansion_f > short.expansion_f


# ---- telling the occupant ----


def _hass(**states):
    table = {k.replace("__", "."): v for k, v in states.items()}
    return SimpleNamespace(states=SimpleNamespace(get=table.get))


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (SimpleNamespace(state="unknown", attributes={"periods": []}), None),
        (SimpleNamespace(state="ok", attributes={}), "unavailable"),
        (SimpleNamespace(state="ok", attributes={"periods": "oops"}), "unavailable"),
        (SimpleNamespace(state="unavailable", attributes={"periods": []}), "unavailable"),
        (None, "missing"),
    ],
)
def test_a_sensor_is_judged_by_its_list(state, status):
    hass = _hass(**({"sensor__peak": state} if state else {}))
    config = {"schedules": [{"hours_entity": "sensor.peak"}, {"hours_entity": "sensor.peak"}, {}]}
    issues = [
        i
        for i in entity_health.run_entity_health_sweep(hass, config)
        if i.config_key == entity_health.TOU_HOURS_CONFIG_KEY
    ]
    assert [i.status for i in issues] == ([status] if status else [])
    assert (read_periods(hass, "sensor.peak") is None) == (status is not None)
    for issue in issues:
        assert "typed in the time-of-use schedule" in entity_health.entity_health_consequence(issue)


def test_an_unavailable_helper_is_reported():
    hass = _hass(schedule__peak=SimpleNamespace(state="unavailable", attributes={}))
    issues = entity_health.run_entity_health_sweep(hass, {"schedules": [{"hours_entity": "schedule.peak"}]})
    assert ("schedule.peak", "unavailable") in {(i.entity_id, i.status) for i in issues}


# ---- the settings form ----


def test_the_form_reads_a_sensor_or_a_schedule_helper():
    hass = _hass(sensor__peak=SimpleNamespace(state="ok", attributes={"periods": [item(at(10), at(14))]}))

    async def week(_hass, entity):
        return SOURCES["helper"] if entity == "schedule.peak" else None

    with patch("custom_components.climate_advisor.tou_hours.async_read_week", week):
        assert found(asyncio.run(async_read_hours(hass, "sensor.peak"))) == [(at(10), at(14))]
        assert asyncio.run(async_read_hours(hass, "sensor.gone")) is None
        assert asyncio.run(async_read_hours(hass, "schedule.peak")) == SOURCES["helper"]


def _submit(saved: str | None, picked: str | None, readable: bool) -> tuple[dict, dict]:
    from tests.test_config_flow import FULL_CONFIG, _make_options_flow, _schedule_fields, _seed_schedule

    seed = _seed_schedule("a", "A", "mon", "16:00:00", "21:00:00", "high")
    flow, captured = _make_options_flow(
        {**FULL_CONFIG, "schedules": [{**seed, **({"hours_entity": saved} if saved else {})}]}
    )

    async def drive():
        await flow.async_step_scheduler({"manage": "a"})
        return await flow.async_step_scheduler_edit(_schedule_fields(**({"hours_entity": picked} if picked else {})))

    async def hours(_hass, _entity):
        return periods_from_attribute([], TZ) if readable else None

    with patch("custom_components.climate_advisor.config_flow.async_read_hours", hours):
        result = asyncio.run(drive())
    return result.get("errors") or {}, captured


def test_a_newly_picked_source_must_give_hours():
    errors, captured = _submit(None, "sensor.price", readable=False)
    assert errors == {"hours_entity": "schedule_hours_unreadable"} and not captured


@pytest.mark.parametrize(
    ("saved", "picked", "readable"),
    [(None, "sensor.price", True), ("sensor.price", "sensor.price", False), ("sensor.price", None, False)],
)
def test_a_readable_the_saved_or_no_source_is_accepted(saved, picked, readable):
    errors, captured = _submit(saved, picked, readable)
    assert not errors
    assert _saved(captured).get("hours_entity") == picked


def _saved(captured: dict) -> dict:
    (row,) = (captured.get("data") or captured)["schedules"]
    return row


def test_the_list_of_schedules_names_the_source():
    row = {**schedule_to_dict(TYPED), "hours_entity": "sensor.price"}
    texts = {"schedule_summary": "{name} — {days} {window} ({cost})"}
    text = config_flow.ClimateAdvisorOptionsFlow._format_schedule_summary(row, texts)
    assert "sensor.price" in text and "16:00" not in text and "  " not in text
