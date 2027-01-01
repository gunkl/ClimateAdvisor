"""Real-HA test for Issue #2173: a thermostat that drops out at bedtime gets the night temperature when it is back.

Occupant story: the thermostat is unavailable for a few minutes around bedtime. Home Assistant skips the bedtime
command without an error, so Climate Advisor believed it was sent. Its one follow-up, 5 minutes later, was lost the
same way, and the bedroom stayed at the daytime temperature until the next 30-minute cycle. Now the current plan is
applied as soon as the thermostat is back.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.house


def _thermostat_entity(house):
    entity = house.hass.data["climate"].get_entity(house.coordinator.config["climate_entity"])
    assert entity is not None, "precondition: the house has a thermostat entity"
    return entity


async def test_the_night_temperature_arrives_when_the_thermostat_is_back(make_house) -> None:
    house = await make_house(
        startup="settled",
        time_zone="UTC",  # the times below are UTC, whatever zone the run uses
        start=datetime(2026, 11, 4, 21, 50, tzinfo=UTC),
        initial_indoor_f=70.0,
        outdoor_f=38.0,
        high_f=45.0,
        low_f=30.0,
        initial_hvac_mode="heat",
        ca_config={"sleep_time": "22:30:00", "wake_time": "06:30:00", "comfort_heat": 70, "sleep_heat": 64},
    )
    await house.advance_to(datetime(2026, 11, 4, 22, 27, tzinfo=UTC))
    day_setpoint = house.thermostat.setpoint_f
    assert day_setpoint == pytest.approx(70, abs=0.6), "precondition: the daytime temperature is set"

    thermostat = _thermostat_entity(house)
    thermostat._attr_available = False
    thermostat.async_write_ha_state()
    await house.advance_to(datetime(2026, 11, 4, 22, 37, tzinfo=UTC))  # out at bedtime and at the follow-up 5 min later
    assert house.state(thermostat.entity_id).state == "unavailable"

    thermostat._attr_available = True
    thermostat.async_write_ha_state()
    await house.advance(minutes=2)  # well before the next 30-minute cycle
    assert house.thermostat.setpoint_f == pytest.approx(64, abs=0.6), "the night temperature never arrived"
