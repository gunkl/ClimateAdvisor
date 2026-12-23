"""Issue #1985: what the dashboard and the assistant say follows who is home at once, without extra commands.

Occupant story: you come home, the heating starts, and Status still says "completely off while nobody is home" for up
to half an hour. The published fields now follow each home/away change; the thermostat hears nothing more than before.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.climate_advisor.const import ATTR_AUTOMATION_STATUS, ATTR_NEXT_ACTION, ATTR_OCCUPANCY_MODE

pytestmark = pytest.mark.house

HOME, VACATION, GUEST = "input_boolean.home", "input_boolean.vacation", "input_boolean.guest"
CHANGES = [
    (HOME, "off", "away"),
    (HOME, "on", "home"),
    (VACATION, "on", "vacation"),
    (VACATION, "off", "home"),
    (HOME, "off", "away"),
    (GUEST, "on", "guest"),
]


@pytest.mark.parametrize("strategy", ["setback", "full_off_away_vacation"])
async def test_status_follows_every_home_away_change(make_house, strategy):
    house = await make_house(
        start=datetime(2026, 1, 15, 16, 0, tzinfo=UTC),
        initial_indoor_f=68.0,
        outdoor_f=25.0,
        high_f=32.0,
        low_f=18.0,
        initial_hvac_mode="heat",
        extra_states={HOME: "on", VACATION: "off", GUEST: "off"},
        ca_config={
            "home_toggle_entity": HOME,
            "vacation_toggle_entity": VACATION,
            "guest_toggle_entity": GUEST,
            "away_strategy_main": strategy,
        },
    )
    coord = house.coordinator
    await house.advance(minutes=12)
    for entity, value, mode in CHANGES:
        mark = len(house.calls)
        house.hass.states.async_set(entity, value)
        for minute in range(20):  # past the confirmation (1 minute) and the away timer (15 minutes)
            await house.advance(minutes=1)
            shown = str(coord.data[ATTR_AUTOMATION_STATUS])
            assert shown == str(coord._compute_automation_status()), (mode, minute)
            assert coord.data[ATTR_OCCUPANCY_MODE] == coord._occupancy_mode, (mode, minute)
        assert coord._occupancy_mode == mode
        off = strategy != "setback" and mode in ("away", "vacation")
        assert ("completely off while nobody is home" in shown) is off
        assert ("completely off while nobody is home" in str(coord.data[ATTR_NEXT_ACTION])) is off
        sent = [c for c in house.calls[mark:] if c.domain == "climate"]
        assert len({(c.service, str(c.data.get("temperature")), c.data.get("hvac_mode")) for c in sent}) <= 2, mode
        assert not [c for c in house.calls[mark:] if c.domain == "notify"]
