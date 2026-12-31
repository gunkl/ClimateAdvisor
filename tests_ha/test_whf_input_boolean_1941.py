"""Real-HA test for Issue #1941: an on/off helper (``input_boolean``) as the whole-house fan.

Occupant story: the fan cannot be switched by Climate Advisor, so the occupant made an on/off helper, picked it as the
whole-house fan and lets an automation run the fan from it. With a window open on a cool morning Climate Advisor turns
the real helper on (with the helper's own service), and off again when the window closes. With the Automation switch
off the helper is never touched. Runs the real ``input_boolean`` integration in a real Home Assistant.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests_ha.house.builder import WHF_HELPER_ENTITY

pytestmark = pytest.mark.house

_HOUSE = {
    "contacts": ["window"],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 7, 15, 9, 0, tzinfo=UTC),
    "initial_indoor_f": 73.0,
    "outdoor_f": 65.0,
    "high_f": 70.0,
    "low_f": 55.0,
    "initial_hvac_mode": "cool",
    "ca_config": {"fan_min_runtime_per_hour": 0, "sensor_debounce_seconds": 30},
}


async def _steps(house, n: int) -> None:
    for _ in range(n):
        await house.advance(seconds=10)


def _helper_calls(house, service: str) -> list:
    return [
        c for c in house.calls if c.origin.startswith("ca:") and c.domain == "input_boolean" and c.service == service
    ]


async def test_climate_advisor_runs_the_helper_like_a_fan(make_house) -> None:
    house = await make_house(fan="whf_helper", **_HOUSE)
    ae = house.coordinator.automation_engine
    try:
        await _steps(house, 36)  # past the start-up window
        await house.open("window")
        await _steps(house, 9)
        assert house.hass.states.get(WHF_HELPER_ENTITY).state == "on", "the helper was not turned on"
        assert ae._natural_vent_active and ae.fan_owner.active
        assert _helper_calls(house, "turn_on"), "turned on with input_boolean.turn_on"

        await _steps(house, 35)  # past the 5-minute fan toggle floor
        await house.close_contact("window")
        await _steps(house, 9)
        assert house.hass.states.get(WHF_HELPER_ENTITY).state == "off", "the helper was not turned off"
        assert _helper_calls(house, "turn_off")
        st = house.sensor("whole_house_fan_recommended")
        assert st.state == "off"
    finally:
        await house.close()


async def test_observe_only_never_touches_the_helper(make_house) -> None:
    house = await make_house(fan="whf_helper", **_HOUSE)
    try:
        await _steps(house, 36)
        await house.set_automation(False)
        await house.open("window")
        await _steps(house, 45)
        assert house.hass.states.get(WHF_HELPER_ENTITY).state == "off"
        assert not _helper_calls(house, "turn_on") and not _helper_calls(house, "turn_off")
        assert house.sensor("whole_house_fan_recommended").state == "on", "the signal still says the fan would help"
    finally:
        await house.close()
