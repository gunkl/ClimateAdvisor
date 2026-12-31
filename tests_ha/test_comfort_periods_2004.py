"""Issue #2004: a comfort period follows a real Home Assistant schedule, on time, in both units.

Occupant view: heating 20 C normally, 22 C while the "Home office" schedule is on. The thermostat changes when the
schedule does, is never taken for a manual change, and the comfort temperature entity keeps showing 20 C.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.comfort_periods import windows_ahead
from custom_components.climate_advisor.llm import _describe

pytestmark = pytest.mark.house


@pytest.mark.parametrize(("units", "shown", "warm"), [("us", 68.0, 72.0), ("metric", 20.0, 71.6)])
async def test_the_period_starts_and_ends_with_its_schedule(make_house, units, shown, warm):
    house = await make_house(
        start=datetime(2026, 1, 15, 18, 0, tzinfo=UTC),
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        units=units,
        ca_config={
            "wake_time": "00:00:00",
            "sleep_time": "23:59:00",
            "comfort_heat": 68.0,
            "comfort_cool": 77.0,
            "comfort_periods": [
                {"id": "o", "name": "Home office", "entity": "schedule.home_office", "heat": 71.6, "cool": 77.0}
            ],
        },
    )
    hass = house.hass
    now = dt_util.now().replace(second=0, microsecond=0)

    def at(minutes: int) -> str:
        return (now + timedelta(minutes=minutes)).strftime("%H:%M:%S")

    # The helper appears after Climate Advisor started, as when Home Assistant loads it later.
    day = now.strftime("%A").lower()
    blocks = [{"from": at(12), "to": at(24)}]
    assert await async_setup_component(hass, "schedule", {"schedule": {"home_office": {"name": "Office", day: blocks}}})
    await house._drain()
    heat = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), house.ca_entry.entry_id)
        if e.unique_id == f"{house.ca_entry.entry_id}_comfort_heat"
    )
    ahead = windows_ahead(house.coordinator.config, dt_util.now(), timedelta(hours=1))
    assert [(a.strftime("%H:%M:%S"), b.strftime("%H:%M:%S"), n) for a, b, n in ahead] == [
        (at(12), at(24), "Home office")
    ]

    # The 7-day calendar, through the real service: today's block at the schedule's own times, in the zone's unit.
    answer = await hass.services.async_call(
        "climate_advisor",
        "get_schedule_week",
        {"entry_id": house.ca_entry.entry_id},
        blocking=True,
        return_response=True,
    )
    week = answer["week"]
    (block,) = [b for d in week["days"] for b in d["blocks"] if b["what"] == 0]
    first = now + timedelta(minutes=12)
    assert week["days"][0]["date"] == now.date().isoformat()
    assert (block["start"], block["end"]) == (first.hour * 60 + first.minute, first.hour * 60 + first.minute + 12)
    assert week["periods"][0]["name"] == "Home office"
    assert week["periods"][0]["heat"] == pytest.approx(71.6 if units == "us" else 22.0)

    seen = []
    for minutes in (10, 4, 8, 4):  # before, just after the start, late in it, just after the end
        await house.advance(minutes=minutes)
        seen.append(round(house.thermostat.setpoint_f, 1))
        assert float(hass.states.get(heat).state) == pytest.approx(shown)
    assert seen == [68.0, warm, warm, 68.0]  # a Fahrenheit thermostat takes whole degrees
    assert not house.coordinator.automation_engine._manual_override_active
    # the schedule's own timer for next week, which Home Assistant only cancels when the entity goes away
    await hass.data["entity_components"]["schedule"].async_remove_entity("schedule.home_office")


@pytest.mark.parametrize(("units", "cool", "normal"), [("us", 74.0, 78.0), ("metric", 23.0, 26.0)])
async def test_a_cooling_period_reads_the_same_everywhere(make_house, units, cool, normal):
    """A hot day: the thermostat, the Cool Threshold sensor and the assistant all give the period's temperature."""
    in_f = (lambda t: t) if units == "us" else (lambda t: t * 9 / 5 + 32)
    period = {"id": "o", "name": "Home office", "entity": "input_boolean.office", "heat": 68.0, "cool": in_f(cool)}
    house = await make_house(
        start=datetime(2026, 7, 15, 18, 0, tzinfo=UTC),
        initial_indoor_f=78.0,
        outdoor_f=95.0,
        high_f=98.0,
        low_f=72.0,
        initial_hvac_mode="cool",
        startup="settled",
        units=units,
        ca_config={
            "wake_time": "00:00:00",
            "sleep_time": "23:59:00",
            "comfort_heat": 68.0,
            "comfort_cool": in_f(normal),
            "comfort_periods": [period],
        },
    )
    hass = house.hass
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"office": None}})
    await house._drain()
    threshold = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), house.ca_entry.entry_id)
        if e.unique_id == f"{house.ca_entry.entry_id}_cool_threshold"
    )
    for service, shown in (("turn_on", cool), ("turn_off", normal)):
        await hass.services.async_call("input_boolean", service, {"entity_id": "input_boolean.office"}, blocking=True)
        await house.advance(minutes=31)
        assert house.thermostat.setpoint_f == pytest.approx(in_f(shown), abs=0.6)
        assert float(hass.states.get(threshold).state) == pytest.approx(shown, abs=0.1)
        told = _describe(hass, house.ca_entry)
        assert told["aiming_for"] == pytest.approx(shown, abs=0.1)
        assert (told.get("comfort_period") or {}).get("cool") == (shown if service == "turn_on" else None)
