"""Real-HA tests for Issue #2004: a comfort period while rooms steer the thermostat, with room offsets.

Occupant story: the home office is kept warmer while someone works there (a comfort period driven by a switch), and two
downstairs rooms steer the one thermostat. When the period starts, the rooms must be judged against the period's
temperatures, and the thermostat must step up from the period's heating temperature, not from the normal one. When the
period ends, both go back. A room that is asked to be 2 F warmer than the house stays 2 F warmer during the period.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.api import async_rooms_payload

pytestmark = pytest.mark.house

SWITCH = "input_boolean.home_office"
DOWN_A = "sensor.living_temperature"
DOWN_B = "sensor.kitchen_temperature"
_TEMP = {"unit_of_measurement": "°F", "device_class": "temperature"}
HEAT, COOL = 68.0, 76.0
PERIOD_HEAT, PERIOD_COOL = 71.0, 78.0


async def _house(make_house, *, a: str, b: str, offset_b: float = 0.0):
    async def _seed(house) -> None:
        house.hass.states.async_set(SWITCH, "off", {})
        house.hass.states.async_set(DOWN_A, a, _TEMP)
        house.hass.states.async_set(DOWN_B, b, _TEMP)

    return await make_house(
        fan="hvac_fan",
        contacts=[],
        startup="settled",
        profile="scripted",
        start=datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
        initial_indoor_f=72.0,
        outdoor_f=30.0,
        high_f=38.0,
        low_f=22.0,
        initial_hvac_mode="heat",
        before_ca_setup=_seed,
        ca_config={
            "comfort_heat": HEAT,
            "comfort_cool": COOL,
            "sleep_time": "22:30",
            "wake_time": "06:30",
            "fan_min_runtime_per_hour": 0,
            "rooms": [
                {"id": "a" * 32, "name": "Living", "sensor": DOWN_A, "drives": "heat"},
                {"id": "b" * 32, "name": "Kitchen", "sensor": DOWN_B, "drives": "heat", "target_offset": offset_b},
            ],
            "comfort_periods": [
                {"id": "o", "name": "Office", "entity": SWITCH, "heat": PERIOD_HEAT, "cool": PERIOD_COOL}
            ],
        },
    )


async def _switch(house, state: str) -> None:
    house.hass.states.async_set(SWITCH, state, {})
    await house._drain()


async def test_steering_steps_up_from_the_periods_temperature_and_back(make_house) -> None:
    house = await _house(make_house, a="63.0", b="65.0")
    await house.advance(minutes=20)
    assert house.thermostat.setpoint_f == HEAT + 4.0, "precondition: the cold rooms steer at the +4 F cap"

    await _switch(house, "on")
    await house.advance(minutes=20)
    assert house.thermostat.setpoint_f == PERIOD_HEAT + 4.0, "the rooms must steer from the period's temperature"

    await _switch(house, "off")
    await house.advance(minutes=20)
    assert house.thermostat.setpoint_f == HEAT + 4.0, "after the period the rooms steer from the normal temperature"


async def test_rooms_warm_enough_normally_are_cold_against_the_period(make_house) -> None:
    house = await _house(make_house, a="69.0", b="69.0")
    await house.advance(minutes=20)
    assert house.thermostat.setpoint_f == HEAT, "69 F satisfies the normal 68 F: nothing to steer"

    await _switch(house, "on")
    await house.advance(minutes=20)
    assert house.thermostat.setpoint_f > PERIOD_HEAT, "69 F is cold against the period's 71 F: the rooms steer"

    # After it the push is measured from the normal temperature again, and rooms past it ease it back to nothing.
    await _switch(house, "off")
    await house.advance(minutes=5)
    assert house.thermostat.setpoint_f <= HEAT + 4.0, "nothing of the period's 71 F may be left"
    for entity in (DOWN_A, DOWN_B):
        house.hass.states.async_set(entity, "70.0", _TEMP)
    await house.advance(minutes=10)
    assert house.thermostat.setpoint_f == HEAT


async def test_a_rooms_offset_is_kept_on_top_of_the_period(make_house) -> None:
    house = await _house(make_house, a="70.0", b="70.0", offset_b=2.0)
    engine = house.coordinator.automation_engine

    async def targets() -> dict[str, tuple[float, float]]:
        rooms = (await async_rooms_payload(house.hass, house.coordinator))["rooms"]
        return {r["id"][0]: (r["target"]["low"], r["target"]["high"]) for r in rooms}

    await house.advance(minutes=5)
    assert await targets() == {"a": (HEAT, COOL), "b": (HEAT + 2, COOL + 2)}
    await _switch(house, "on")
    await house.advance(minutes=5)
    assert await targets() == {"a": (PERIOD_HEAT, PERIOD_COOL), "b": (PERIOD_HEAT + 2, PERIOD_COOL + 2)}
    # 70 F and 70 F - 2 average 69 F: that is what the steering compares with the period's 71 F
    assert engine.steering.room_steering_view().heating.average_f == pytest.approx(69.0)


@pytest.mark.parametrize(
    ("units", "band"), [("us", "Comfort Period Office: 71–78°F"), ("metric", "Comfort Period Office: 22–26°C")]
)
async def test_the_briefing_lists_the_coming_period_with_its_temperatures(make_house, units, band) -> None:
    """Occupant story: the morning briefing says "Heat at 68". The office gets 71 F later: it says that too."""
    house = await make_house(
        start=datetime(2026, 1, 15, 18, 0, tzinfo=UTC),
        initial_indoor_f=68.0,
        outdoor_f=30.0,
        high_f=38.0,
        low_f=22.0,
        initial_hvac_mode="heat",
        startup="settled",
        units=units,
        ca_config={
            "comfort_heat": HEAT,
            "comfort_cool": COOL,
            "wake_time": "00:00:00",
            "sleep_time": "23:59:00",
            "comfort_periods": [
                {"id": "o", "name": "Office", "entity": "schedule.office", "heat": PERIOD_HEAT, "cool": PERIOD_COOL}
            ],
        },
    )
    hass = house.hass
    now = dt_util.now().replace(second=0, microsecond=0)
    block = {"from": f"{now + timedelta(hours=2):%H:%M:%S}", "to": f"{now + timedelta(hours=4):%H:%M:%S}"}
    day = now.strftime("%A").lower()
    assert await async_setup_component(hass, "schedule", {"schedule": {"office": {"name": "Office", day: [block]}}})
    await house._drain()
    await house.advance(minutes=6)
    c = house.coordinator
    full, short = c.briefing.build_text(c._current_classification)
    hours = [f"{now + timedelta(hours=h):%I:%M %p}".lstrip("0") for h in (2, 4)]
    await hass.data["entity_components"]["schedule"].async_remove_entity("schedule.office")
    for text in (full, short):
        assert f"{band}, {hours[0]} to {hours[1]}" in text, text
    assert "comfort period Office starts" in full, "Today's Steps lists the start"
    assert "comfort period Office ends" in full
