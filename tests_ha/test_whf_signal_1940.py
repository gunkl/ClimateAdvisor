"""Real-HA test for Issue #1940: the "Whole-house fan recommended" signal.

Occupant story: the window is open on a cool morning in a warm house.
``binary_sensor.<zone>_whole_house_fan_recommended`` turns on, so the household's own automation can run a fan Climate
Advisor cannot switch. It says the same with the
Automation switch off, stays on while the occupant runs the fan by hand, and turns off when the window closes. A
house without the whole-house fan mode has no such entity. Runs the real integration in a real Home Assistant.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.house

_KEY = "whole_house_fan_recommended"
_HOUSE = {
    "contacts": ["window"],
    "startup": "settled",
    "profile": "scripted",  # indoor stays put
    "start": datetime(2026, 7, 15, 9, 0, tzinfo=UTC),
    "initial_indoor_f": 73.0,  # above mid-band 72.5 F: a cooling need
    "outdoor_f": 65.0,
    "high_f": 70.0,
    "low_f": 55.0,
    "initial_hvac_mode": "cool",
    "ca_config": {"fan_min_runtime_per_hour": 0, "sensor_debounce_seconds": 30},
}


async def _past_startup(house) -> None:
    for _ in range(36):
        await house.advance(seconds=10)  # past the 300 s start-up window


async def _settle_open(house) -> None:
    for _ in range(9):
        await house.advance(seconds=10)  # past the 30 s debounce


@pytest.mark.parametrize("automation", [True, False], ids=["automation_on", "automation_off"])
async def test_on_with_a_window_open_and_cooler_air_outside(make_house, automation) -> None:
    house = await make_house(fan="whf", **_HOUSE)
    try:
        await _past_startup(house)
        if not automation:
            await house.set_automation(False)
        st = house.sensor(_KEY)
        assert st.state == "off" and st.attributes["reason"] == "windows_closed", st
        await house.open("window")
        await _settle_open(house)
        st = house.sensor(_KEY)
        assert st.state == "on", st
        assert st.attributes["reason"] in ("free_cooling", "soft_start"), st
        if not automation:
            assert not house.fan.is_on, "observe-only: Climate Advisor never ran the fan"

        await house.close_contact("window")
        await _settle_open(house)
        st = house.sensor(_KEY)
        assert (st.state, st.attributes["reason"]) == ("off", "windows_closed"), st
    finally:
        house.fan.close()
        await house.close()


async def test_stays_on_while_the_occupant_runs_the_fan(make_house) -> None:
    house = await make_house(fan="whf", **_HOUSE)
    try:
        await _past_startup(house)
        await house.set_automation(False)  # nothing of Climate Advisor's runs the fan
        await house.open("window")
        await _settle_open(house)
        await house.occupant_presses_fan(True)
        await house.advance(minutes=6)  # the 5-minute tick re-reads it
        st = house.sensor(_KEY)
        assert st.state == "on" and st.attributes["fan_running"] is True, st
    finally:
        house.fan.close()
        await house.close()


async def test_no_entity_without_the_whole_house_fan_mode(make_house) -> None:
    house = await make_house(fan="hvac_fan", **_HOUSE)
    try:
        with pytest.raises(KeyError):
            house.sensor(_KEY)
    finally:
        await house.close()
