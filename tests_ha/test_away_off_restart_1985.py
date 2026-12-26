"""Real-HA tests for Issue #1985: off while nobody is home, restarted past a safe temperature.

Occupant story: on vacation the heat pump is really off, so its compressor does not keep starting and stopping. When the
house falls below the lowest safe temperature Home Assistant starts it again for one real run past
it, then turns it off.
A restart of Home Assistant goes by the room as it is then.
"""

from __future__ import annotations

import pytest

from custom_components.climate_advisor import llm
from custom_components.climate_advisor.safety_hold import RESTART_LOW
from tests_ha.test_away_full_off_1985 import _COLD, _VAC, _starts

pytestmark = pytest.mark.house

_LOW = 60.0


def _settings(indoor_f: float) -> dict:
    ca = {**_COLD["ca_config"], "away_strategy_main": "off_restart_vacation", "safety_heat": _LOW}
    return {**_COLD, "initial_indoor_f": indoor_f, "ca_config": ca}


async def test_really_off_then_restarted_below_the_safe_temperature_then_off_again(make_house) -> None:
    house = await make_house(**_settings(66.0))
    await house.advance(minutes=15)
    assert house.coordinator._occupancy_mode == "vacation"
    assert house.thermostat.mode == "off"
    assert house.coordinator.automation_engine.full_off_now()
    # asked "is the house protected?", the assistant says it is, but only while Home Assistant and Wi-Fi work
    off = llm._describe(house.hass, house.ca_entry, {})["away_off"]
    assert "freezing" not in off["unprotected"]
    assert "freezing" in off["protected_only_while_home_assistant_and_wifi_work"]

    async def run_until(mode: str, *, hours: int) -> float:
        """The coldest room reading until the thermostat goes to ``mode``."""
        coldest = house.thermostat.indoor_f
        for _ in range(hours * 12):
            await house.advance(minutes=5)
            coldest = min(coldest, house.thermostat.indoor_f)
            if house.thermostat.mode == mode:
                return coldest
        pytest.fail(f"the thermostat never went to {mode}")

    assert _LOW - 2.0 < await run_until("heat", hours=12) < _LOW, "started as soon as the room passed the limit"
    assert house.coordinator.automation_engine._away_restart.why == RESTART_LOW
    run = house.coordinator.automation_engine.restart_run_now()
    assert run is not None and _LOW + 1.0 < run.stop_f < run.target_f
    status = llm._describe(house.hass, house.ca_entry, {})["away_off"]
    assert status["restarted_target"] == round(run.target_f, 1) and status["off_again_at"] == round(run.stop_f, 1)
    # steady cold: the heating itself brings the room to the stop point, and it is really off again
    house.set_outdoor(45.0, high_f=47.0, low_f=43.0)
    await run_until("off", hours=24)
    assert house.thermostat.indoor_f >= run.stop_f - 0.5
    await run_until("heat", hours=24)  # and one more run when the room is cold again


@pytest.mark.parametrize(("indoor_f", "mode"), [(66.0, "off"), (58.0, "heat")])
async def test_a_restart_of_home_assistant_decides_from_the_room(make_house, indoor_f: float, mode: str) -> None:
    house = await make_house(**_settings(indoor_f))
    await house.advance(minutes=15)
    assert house.thermostat.mode == mode
    mark = len(house.calls)
    await house.restart()
    await house.advance(minutes=15)
    assert house.thermostat.mode == mode
    engine = house.coordinator.automation_engine
    assert bool(engine.full_off_now()) is (mode == "off")
    if mode == "heat":
        assert engine._away_restart.why == RESTART_LOW
    else:
        assert _starts(house, mark) == []

    house.hass.states.async_set(_VAC, "off")
    await house.advance(minutes=5)
    assert house.coordinator._occupancy_mode == "home"
    assert house.thermostat.mode == "heat"
