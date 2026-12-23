"""Issues #2004 / #2008: "Start early" in a real Home Assistant, on a simulated house, in both units.

Occupant view: a comfort period at 72 F starts at a set time. With "Start early" on, heating starts ahead and the room
is there at that time; without it, that time is when heating starts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

pytestmark = pytest.mark.house


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize("early", [True, False])
async def test_the_room_is_ready_at_the_set_time(make_house, hass, units, early):
    house = await make_house(
        profile="closed_loop",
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
                {"id": "o", "name": "Office", "entity": "schedule.office", "heat": 71.6, "cool": 77.0}
                | ({"start_early": True} if early else {})
            ],
        },
    )
    now = dt_util.now().replace(second=0, microsecond=0)
    ready = now + timedelta(minutes=75)
    blocks = [{"from": ready.strftime("%H:%M:%S"), "to": (ready + timedelta(hours=1)).strftime("%H:%M:%S")}]
    day = now.strftime("%A").lower()
    assert await async_setup_component(hass, "schedule", {"schedule": {"office": {"name": "Office", day: blocks}}})
    await house._drain()
    coord = house.coordinator
    await house.advance(minutes=20)
    setpoints = {}
    if early:
        (plan,) = coord.early.planned_steps()
        assert plan[1] == ready and now + timedelta(minutes=20) < plan[0] < ready
        # nothing is learned in a new home: the fixed 45 minutes, and it says so
        assert plan[0] >= ready - timedelta(minutes=50) and coord.early.learning_lead() == 45
    for minute in (25, 40, 74, 80):
        await house.advance(minutes=minute - round((dt_util.now() - now).total_seconds() / 60))
        setpoints[minute] = round(house.thermostat.setpoint_f)
        if minute == 40 and early:
            assert coord.early.running is not None and coord._compute_automation_status().code == "early_start"
            assert coord._build_state_dict()["early_start"]
    assert setpoints == ({25: 68, 40: 72, 74: 72, 80: 72} if early else {25: 68, 40: 68, 74: 68, 80: 72})
    assert not coord.automation_engine._manual_override_active
    if early:
        assert coord.early.running is None and "early_start" not in coord._build_state_dict()
    else:
        assert coord.early.starts is None and "_early_start_live" not in coord.config
    await hass.data["entity_components"]["schedule"].async_remove_entity("schedule.office")
