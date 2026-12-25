"""Issue #891: high-cost hours from Home Assistant entities, with the examples the documentation and assistant give."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from homeassistant.core import SupportsResponse
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import guide_examples as ge

pytestmark = pytest.mark.house

SENSOR = "sensor.high_cost_periods"
START = datetime(2026, 1, 13, 14, 0, tzinfo=UTC)
PEAK = {
    "id": "peak",
    "name": "Peak",
    "days": ["mon"],
    "start": "01:00",
    "end": "02:00",
    "cost_tag": "high",
    "during_period": "lower",
}


async def _house(make_house, hours_entity: str, **more: Any):
    return await make_house(
        outdoor_f=30.0,
        high_f=36.0,
        low_f=24.0,
        initial_indoor_f=68.0,
        start=START,
        ca_config={"schedules": [{**PEAK, "hours_entity": hours_entity, **more}]},
    )


def _windows(house) -> list[tuple[datetime, datetime]]:
    now = dt_util.now()
    return [
        (p.start.astimezone(UTC), p.end.astimezone(UTC))
        for p in house.coordinator._tou_peak_windows(now, timedelta(days=2))
    ]


def _hour(n: int) -> datetime:
    return START + timedelta(hours=n)


def _list(*spans: tuple[int, int]) -> dict[str, Any]:
    return {"periods": [{"start": _hour(a).isoformat(), "end": _hour(b).isoformat()} for a, b in spans]}


async def test_a_new_list_is_followed_at_once_though_the_state_stays_the_same(make_house) -> None:
    house = await _house(make_house, SENSOR)
    hass = house.hass
    assert _windows(house) == []  # no sensor yet: the typed hours (Monday night)
    hass.states.async_set(SENSOR, "ok", _list((3, 5)))
    await hass.async_block_till_done()
    assert _windows(house) == [(_hour(3), _hour(5))]
    hass.states.async_set(SENSOR, "ok", _list((4, 6), (8, 9)))
    await hass.async_block_till_done()
    assert _windows(house) == [(_hour(4), _hour(6)), (_hour(8), _hour(9))]
    hass.states.async_set(SENSOR, "ok", _list())
    await hass.async_block_till_done()
    assert _windows(house) == []


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the helper's own timer for its next change
async def test_a_schedule_helper_gives_the_hours_before_the_first_plan(make_house, expected_lingering_timers) -> None:
    house = await _house(make_house, "schedule.power_peak")
    hass = house.hass
    local = dt_util.as_local(_hour(3))
    day = [{"from": local.strftime("%H:%M:%S"), "to": (local + timedelta(hours=2)).strftime("%H:%M:%S")}]
    names = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    helper = {"power_peak": {"name": "Power peak", names[local.weekday()]: day}}
    assert await async_setup_component(hass, "schedule", {"schedule": helper})
    await hass.async_block_till_done()
    assert _windows(house) == [(_hour(3), _hour(5))]
    await hass.config_entries.async_reload(house.ca_entry.entry_id)
    await hass.async_block_till_done()
    watch = house.ca_entry.runtime_data
    coordinator = getattr(watch, "coordinator", watch)
    assert coordinator._tou_hours_watch.hours("schedule.power_peak") is not None


# ---- the examples ----


def _prices(slots: dict[int, float]) -> list[tuple[datetime, float]]:
    """A price per hour for the day around START, 0.10 unless ``slots`` (hours from START) says otherwise."""
    return [(_hour(n), slots.get(n, 0.10)) for n in range(-6, 18)]


async def _example(hass, doc: str) -> None:
    (example,) = [e for e in ge.GUIDE_EXAMPLES["high_cost_hours"] if e.doc == doc]
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "template", yaml.safe_load(ge.render(example, {}, "celsius")))
    await hass.async_block_till_done()


EXPECTED = [(_hour(3), _hour(5)), (_hour(8), _hour(9))]
DEAR = {3: 0.31, 4: 0.29, 8: 0.40}


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_nord_pool_example(make_house, expected_lingering_timers) -> None:
    house = await _house(make_house, SENSOR)
    today = dt_util.now().date()

    async def get(call) -> dict[str, Any]:
        rows = [
            {"start": t.isoformat(), "end": (t + timedelta(hours=1)).isoformat(), "price": p * 1000}
            for t, p in _prices(DEAR)
        ]
        return {"SE3": rows if str(call.data["date"]) == str(today) else []}  # tomorrow's are not out yet

    house.hass.services.async_register("nordpool", "get_prices_for_date", get, supports_response=SupportsResponse.ONLY)
    await _example(house.hass, "nord-pool")
    await house.advance(minutes=16)
    assert _windows(house) == EXPECTED


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_tibber_example(make_house, expected_lingering_timers) -> None:
    house = await _house(make_house, SENSOR)

    async def get(call) -> dict[str, Any]:
        first, last = (dt_util.parse_datetime(call.data[k]) for k in ("start", "end"))
        assert last - first >= timedelta(hours=47)
        return {"prices": {"Home": [{"start_time": t.isoformat(), "price": p} for t, p in _prices(DEAR)]}}

    house.hass.services.async_register("tibber", "get_prices", get, supports_response=SupportsResponse.ONLY)
    await _example(house.hass, "tibber")
    await house.advance(minutes=16)
    assert _windows(house) == EXPECTED


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_emhass_example(make_house, expected_lingering_timers) -> None:
    house = await _house(make_house, SENSOR)
    rows = [{"date": t.isoformat(), "unit_load_cost": str(p)} for t, p in _prices(DEAR) if t >= START]
    house.hass.states.async_set("sensor.your_unit_load_cost", "0.1", {"unit_load_cost_forecasts": rows})
    await _example(house.hass, "emhass")
    assert _windows(house) == EXPECTED


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_calendar_example(make_house, expected_lingering_timers) -> None:
    house = await _house(make_house, SENSOR)

    async def get(call) -> dict[str, Any]:
        (calendar,) = call.data["entity_id"]
        return {
            calendar: {"events": [{"start": a.isoformat(), "end": b.isoformat(), "summary": "x"} for a, b in EXPECTED]}
        }

    house.hass.services.async_register("calendar", "get_events", get, supports_response=SupportsResponse.ONLY)
    await _example(house.hass, "a-calendar")
    await house.advance(minutes=16)
    assert _windows(house) == EXPECTED


PACIFIC = ZoneInfo("America/Los_Angeles")
RATE_URL = "https://midasapi.energy.ca.gov/api/valuedata?id=USCA-PGPG-0200-0000&querytype=alldata"


def _rate(now: datetime, *, corrected: bool = False) -> dict[str, Any]:
    """E-TOU-D as published: 5-8 PM on weekdays, in UTC, with the clock of the first of the month all month long
    (November 2026 was an hour early until December), or ``corrected`` as it should be."""
    rows = []
    first = now.astimezone(PACIFIC).date() - timedelta(days=60)
    for day in (first + timedelta(days=n) for n in range(63)):
        for hour in range(24):
            clock = datetime(day.year, day.month, day.day if corrected else 1, 12 if corrected else 0, tzinfo=PACIFIC)
            start = datetime(day.year, day.month, day.day, hour, tzinfo=UTC) - clock.utcoffset()
            peak = day.weekday() < 5 and 17 <= hour < 20
            rows.append(
                {
                    "ValueName": "winter peak" if peak else "winter off peak",
                    "DateStart": f"{start:%Y-%m-%d}",
                    "DateEnd": f"{start:%Y-%m-%d}",
                    "TimeStart": f"{start:%H:%M:%S}",
                    "TimeEnd": f"{start:%H}:59:59",
                    "Value": 0.39 if peak else 0.35,
                }
            )
    return {"RateID": "USCA-PGPG-0200-0000", "ValueInformation": rows}


async def _pge(make_house, mock, start: datetime, **answer: Any):
    house = await make_house(
        outdoor_f=45.0,
        high_f=55.0,
        low_f=40.0,
        initial_indoor_f=68.0,
        start=start.astimezone(UTC),
        time_zone="America/Los_Angeles",
        ca_config={"schedules": [{**PEAK, "hours_entity": SENSOR}]},
    )
    mock.get(RATE_URL, headers={"Content-Type": "application/json"}, **answer)
    (example,) = [e for e in ge.GUIDE_EXAMPLES["high_cost_hours"] if e.doc == "pge"]
    config = yaml.safe_load(ge.render(example, {}, "celsius"))
    assert await async_setup_component(house.hass, "rest_command", config)
    await _example(house.hass, "pge")
    house.hass.bus.async_fire("event_template_reloaded")
    await house.hass.async_block_till_done()
    return house


def _evenings(house) -> list[tuple[int, int, int]]:
    """(day, first hour, last hour) of each period on the household's clock."""
    return [
        (a.astimezone(PACIFIC).day, a.astimezone(PACIFIC).hour, b.astimezone(PACIFIC).hour) for a, b in _windows(house)
    ]


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.parametrize("corrected", [False, True])
@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 10, 20, 10, tzinfo=PACIFIC),
        datetime(2026, 11, 3, 10, tzinfo=PACIFIC),  # the clocks went back on 1 November
        datetime(2026, 11, 24, 10, tzinfo=PACIFIC),
        datetime(2027, 3, 16, 10, tzinfo=PACIFIC),  # and forward on 14 March
    ],
    ids=str,
)
async def test_the_pge_example_keeps_the_real_hours_through_a_clock_change(
    make_house, aioclient_mock, now, corrected, expected_lingering_timers
) -> None:
    house = await _pge(make_house, aioclient_mock, now, json=_rate(now, corrected=corrected))
    assert _evenings(house) == [(now.day, 17, 20), (now.day + 1, 17, 20)]


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_pge_example_keeps_its_hours_while_the_service_is_down(
    make_house, aioclient_mock, expected_lingering_timers
) -> None:
    now = datetime(2027, 1, 14, 10, tzinfo=PACIFIC)  # a Thursday
    house = await _pge(make_house, aioclient_mock, now, json=_rate(now))
    before = _evenings(house)
    assert before == [(14, 17, 20), (15, 17, 20)]
    aioclient_mock.clear_requests()
    aioclient_mock.get(RATE_URL, exc=TimeoutError())
    house.hass.bus.async_fire("event_template_reloaded")
    await house.hass.async_block_till_done()
    assert _evenings(house) == before


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.parametrize(
    "answer",
    [{"status": 404, "json": {"detail": "RIN not found"}}, {"json": {"ValueInformation": []}}],
    ids=["unknown", "retired"],
)
async def test_the_pge_example_with_a_rate_that_has_no_hours_uses_the_typed_ones(
    make_house, aioclient_mock, answer, expected_lingering_timers
) -> None:
    house = await _pge(make_house, aioclient_mock, datetime(2027, 1, 14, 10, tzinfo=PACIFIC), **answer)
    assert house.coordinator._tou_hours_watch.hours(SENSOR) is None
