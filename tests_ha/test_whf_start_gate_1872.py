"""Real-HA tests for Issue #1872: the whole-house fan start gate on a cold morning, and the occupant's heat change
across a restart.

Occupant story (2026-12-10): 44 F outside, a window open, the occupant had switched the heat on by hand and the house
was just below 70 F. After a Home Assistant restart Climate Advisor turned the heat Off and ran the whole-house fan.
Now the occupant's change survives the restart (window still open, thermostat still in heat), and a house that was
just heated is not vented with cold air. Real Home Assistant, the real coordinator, engine and thermostat simulation.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.house

_COLD = {
    "contacts": ["window"],
    "startup": "settled",
    "profile": "scripted",  # indoor stays where the test puts it
    "start": datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
    "initial_indoor_f": 69.6,
    "outdoor_f": 44.4,
    "high_f": 48.0,
    "low_f": 38.0,
    "initial_hvac_mode": "heat",
}


async def _steps(house, seconds: float, step: float = 10) -> None:
    for _ in range(int(seconds // step)):
        await house.advance(seconds=step)


def _ca_fan_starts(house) -> list:
    return [c for c in house.calls if c.origin.startswith("ca:") and c.domain == "fan" and c.service == "turn_on"]


def _thermostat_mode(house) -> str:
    from tests_ha.house.builder import CLIMATE_ENTITY

    return str(house.hass.states.get(CLIMATE_ENTITY).state)


async def test_occupant_heat_with_a_window_open_survives_a_restart(make_house, caplog) -> None:
    """The incident path: heat set by hand, window open (protected, not paused), restart -> still heat, no fan."""
    caplog.set_level(logging.INFO, logger="custom_components.climate_advisor")
    house = await make_house(
        fan="whf",
        ca_config={"fan_min_runtime_per_hour": 0, "sensor_debounce_seconds": 30, "manual_grace_seconds": 3 * 3600},
        **_COLD,
    )
    await _steps(house, 360)  # past the start-up window
    # The occupant turns the heat up by hand (a setpoint change always confirms as a manual override).
    await house.occupant_sets_thermostat(setpoint_f=72.0)
    await _steps(house, 900)  # past the override confirmation
    ae = house.coordinator.automation_engine
    assert ae._manual_override_active and ae._manual_override_mode == "heat", "precondition: a confirmed heat change"
    await house.open("window")
    await _steps(house, 120)  # past the contact debounce
    assert _thermostat_mode(house) == "heat", "precondition: the protected heat change is not paused for the window"
    starts_before = len(_ca_fan_starts(house))

    await house.restart(down_for_seconds=60, settle=False)
    await _steps(house, 600)  # through the 300 s start-up window (coalescing) and beyond

    ae = house.coordinator.automation_engine
    assert "Manual override restored after restart: mode=heat" in caplog.text
    assert ae._manual_override_active and ae._manual_override_mode == "heat"
    assert _thermostat_mode(house) == "heat", "the restart turned the occupant's heat off"
    assert len(_ca_fan_starts(house)) == starts_before, "Climate Advisor started the fan after the restart"


_MILD = {
    "contacts": ["window"],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 10, 15, 8, 0, tzinfo=UTC),  # morning: the outdoor curve is near its low
    "initial_indoor_f": 72.0,
    "outdoor_f": 60.0,
    "high_f": 74.0,  # no cooling need (below comfort_cool 75) and no "no cooling day" (not below 73)
    "low_f": 58.0,
    "initial_hvac_mode": "heat",
}


async def _mild_house(make_house, *, heated: bool):
    house = await make_house(
        fan="whf", ca_config={"fan_min_runtime_per_hour": 0, "sensor_debounce_seconds": 30}, **_MILD
    )
    await _steps(house, 360)
    if heated:
        house.set_indoor(66.0)  # below the 70 F floor: the thermostat heats
        await _steps(house, 1500)
        house.set_indoor(72.0)  # warm again: the heating stops
        await _steps(house, 120)
    return house


async def test_recent_heating_alone_refuses_the_start(make_house) -> None:
    """Only the recent-heating guard refuses: the forecast neither needs cooling nor marks a no-cooling day, the house
    is above its cycle-off point and the default fan rate is too slow to reach the floor within an hour."""
    house = await _mild_house(make_house, heated=True)
    ae = house.coordinator.automation_engine
    from homeassistant.util import dt as dt_util

    assert ae.radiator.heating_minutes_in_window(dt_util.now()) >= 10, "precondition: the house was heated"
    await house.open("window")
    await _steps(house, 120)
    assert not _ca_fan_starts(house), "Climate Advisor vented a house it had just heated"
    assert any(e.get("type") == "nat_vent_recent_heat_skip" for e in house.coordinator._event_log)


async def test_control_without_recent_heating_the_fan_starts(make_house) -> None:
    """Control: the same house without the heating run starts the fan, so the test above is not vacuous."""
    house = await _mild_house(make_house, heated=False)
    await house.open("window")
    await _steps(house, 120)
    assert _ca_fan_starts(house), "the fan should start: outdoor air is cooler and nothing refuses it"
