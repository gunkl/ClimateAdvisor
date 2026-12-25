"""Issue #891: high-cost hours from Home Assistant entities, with the examples the documentation and assistant give."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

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
