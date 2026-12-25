"""Issue #2081: nobody home, the thermostat switched Off by hand, a winter night.

When Climate Advisor takes over again the thermostat must come back on the side the day needs. It came back in cooling
on every Away / Vacation day, so heating was not standing by in an empty house.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

HOME, VACATION = "input_boolean.home", "input_boolean.vacation"
CONFIG = {
    "home_toggle_entity": HOME,
    "vacation_toggle_entity": VACATION,
    "comfort_heat": 69.8,
    "comfort_cool": 75.2,
    "setback_heat": 62.6,
    "setback_cool": 78.8,
}
# outdoor now, forecast high, forecast low, indoor, month, the side the thermostat must come back on
DAYS = {
    "cool_day": (39.0, 54.0, 33.0, 66.7, 1, "heat"),
    "mild_day_cold_outside": (45.0, 66.0, 40.0, 68.0, 1, "heat"),
    "mild_day_warm_room": (58.0, 70.0, 50.0, 74.0, 7, "cool"),
    "mild_day_warmer_outside": (74.0, 74.0, 60.0, 66.0, 7, "cool"),
    "hot_day": (88.0, 97.0, 72.0, 72.0, 7, "cool"),
}


@pytest.mark.parametrize("occupancy", ["away", "vacation"])
@pytest.mark.parametrize("day", list(DAYS))
async def test_an_empty_house_comes_back_on_the_side_the_day_needs(make_house, day, occupancy) -> None:
    outdoor, high, low, indoor, month, expected = DAYS[day]
    house = await make_house(
        outdoor_f=outdoor,
        high_f=high,
        low_f=low,
        initial_indoor_f=indoor,
        extra_states={HOME: "off", VACATION: "on" if occupancy == "vacation" else "off"},
        ca_config=CONFIG,
        start=datetime(2026, month, 14, 18, 0, tzinfo=UTC),
    )
    await house.advance(minutes=45)
    house.set_indoor(indoor)
    assert house.coordinator._occupancy_mode == occupancy

    await house.occupant_sets_thermostat(mode="off")
    for _ in range(39):  # 10 minutes to confirm the change, then the 30-minute pause
        await house.advance(minutes=1)
        house.set_indoor(indoor)
    assert house.thermostat.mode == "off", "the pause after the person's own change must hold"

    await house.advance(minutes=2)
    assert house.thermostat.mode == expected
