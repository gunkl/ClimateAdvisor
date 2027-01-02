"""Issues #2097 and #2098: what the assistant says about unreadable high-cost hours, and about the coming ones."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import feature_states, llm

pytestmark = pytest.mark.house

SENSOR = "sensor.high_cost_periods"
START = datetime(2026, 1, 13, 14, 0, tzinfo=UTC)  # a Tuesday
PEAK = {"id": "peak", "name": "Secret name", "days": ["mon"], "start": "01:00", "end": "02:00", "cost_tag": "high"}


async def _house(make_house, **more: Any):
    return await make_house(
        outdoor_f=50.0,
        high_f=60.0,
        low_f=45.0,
        initial_indoor_f=68.0,
        start=START,
        ca_config={"schedules": [{**PEAK, **more}]},
    )


def _list(*spans: tuple[int, int]) -> dict[str, Any]:
    at = [(START + timedelta(hours=a), START + timedelta(hours=b)) for a, b in spans]
    return {"periods": [{"start": a.isoformat(), "end": b.isoformat()} for a, b in at]}


def _hours_problems(house) -> list[dict[str, Any]]:
    found = llm._setting_problems(house.hass, house.ca_entry, {})
    return [p for p in found if p.get("setting") == "schedules.hours_entity"]


async def _set(house, state: str, attributes: dict[str, Any]) -> None:
    house.hass.states.async_set(SENSOR, state, attributes)
    await house.hass.async_block_till_done()


@pytest.mark.parametrize(
    "attributes",
    [{}, {"periods": None}, {"periods": [{"start": "2026-01-13T18:00:00+00:00"}]}, {"periods": "tonight"}],
)
async def test_a_working_sensor_with_an_unreadable_list_is_not_called_unavailable(make_house, attributes) -> None:
    house = await _house(make_house, hours_entity=SENSOR)
    await _set(house, "on", attributes)
    (found,) = _hours_problems(house)
    text = str(found)
    assert "periods attribute" in text and "typed days and times apply" in text
    assert "is unavailable" not in text and "batteries" not in text


async def test_a_sensor_that_is_really_out_keeps_the_device_advice(make_house) -> None:
    house = await _house(make_house, hours_entity=SENSOR)
    (missing,) = _hours_problems(house)
    assert "does not exist" in str(missing)
    await _set(house, "unavailable", {})
    (out,) = _hours_problems(house)
    assert "is unavailable" in str(out) and "batteries" in str(out)
    await _set(house, "on", _list())
    assert _hours_problems(house) == []


async def test_the_coming_periods_and_where_they_come_from(make_house) -> None:
    house = await _house(make_house, hours_entity=SENSOR)
    await _set(house, "on", _list((3, 5), (8, 9)))
    said = feature_states._high_cost_hours(house.coordinator)
    want = [
        {
            "start": dt_util.as_local(START + timedelta(hours=a)).isoformat(timespec="minutes"),
            "end": dt_util.as_local(START + timedelta(hours=b)).isoformat(timespec="minutes"),
        }
        for a, b in ((3, 5), (8, 9))
    ]
    assert said == {"coming": want, "more_after_these": False, "hours_from": "the chosen helper or sensor"}
    assert "Secret name" not in str(said)
    await _set(house, "on", _list())
    assert feature_states._high_cost_hours(house.coordinator)["coming"] == []


async def test_the_typed_backup_is_named_and_a_long_weekend_is_bridged(make_house) -> None:
    house = await _house(make_house, hours_entity=SENSOR)
    await _set(house, "on", {"periods": "broken"})
    said = feature_states._high_cost_hours(house.coordinator)
    assert "backup" in said["hours_from"]
    assert len(said["coming"]) == 1  # next Monday, six days away


async def test_a_period_with_no_choice_during_it_is_listed_and_the_list_is_capped(make_house) -> None:
    house = await _house(make_house, hours_entity=SENSOR)
    await _set(house, "on", _list(*((h, h + 1) for h in range(2, 20, 2))))
    said = feature_states._high_cost_hours(house.coordinator)
    assert len(said["coming"]) == feature_states.HIGH_COST_PERIODS_MAX and said["more_after_these"] is True


async def test_typed_hours_and_no_field_without_a_high_cost_schedule(make_house) -> None:
    house = await _house(make_house)
    assert feature_states._high_cost_hours(house.coordinator)["hours_from"] == "typed days and times"
    house.coordinator.tou._schedules = ()
    assert feature_states._high_cost_hours(house.coordinator) is None


async def test_describe_zone_carries_the_coming_hours(make_house) -> None:
    house = await _house(make_house)
    data = house.coordinator.data
    said = feature_states.feature_states(house.hass, house.ca_entry, house.coordinator, data, {})
    assert said["high_cost_hours"] == feature_states._high_cost_hours(house.coordinator)
    assert len(said["high_cost_hours"]["coming"]) == 1
