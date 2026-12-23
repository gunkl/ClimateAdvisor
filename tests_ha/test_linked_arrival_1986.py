"""Issue #1986 with #1981: a linked room gets ready for the main zone's arrival window, on two loaded zones.

Occupant view: the family is away and says once, on the main zone, when it expects to be home. The bedroom's own heater
gets the bedroom ready too. A room that is not home and away with the house is left alone.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.util import dt as dt_util

from tests_ha.test_linked_zones_1986 import _link, _reload
from tests_ha.test_zone_param_1418 import _add_zone

_HOME = "input_boolean.house"


async def _action(house, entry, action: str, **data):
    return await house.hass.services.async_call(
        "climate_advisor", action, {"entry_id": entry.entry_id, **data}, blocking=True, return_response=True
    )


@pytest.mark.parametrize("units", ["us", "metric"])
async def test_a_linked_room_gets_ready_with_the_house(make_house, units) -> None:
    house = await make_house(units=units, profile="scripted", initial_indoor_f=62.0)
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, "Bedroom", 66.0, 78.0)
    try:
        hass.states.async_set(_HOME, "off")
        hass.config_entries.async_update_entry(main, data={**main.data, "home_toggle_entity": _HOME})
        await _reload(hass, main)
        await _link(hass, room, linked_main_zone=main.entry_id)
        await house.advance(minutes=20)

        def window(entry):
            return entry.runtime_data.arrival.window

        def floor(entry) -> float:
            coordinator = entry.runtime_data
            return coordinator.automation_engine._resolved_comfort_band(coordinator.current_classification).floor

        assert room.runtime_data._occupancy_mode == "away" and floor(room) < 65.0

        # set once, on the main zone: the room gets ready to its own temperature
        now = dt_util.now().replace(second=0, microsecond=0)
        await _action(
            house, main, "set_arrival_window", earliest=now + timedelta(minutes=10), latest=now + timedelta(hours=3)
        )
        assert window(room).latest == window(main).latest
        await house.advance(minutes=15)
        assert room.runtime_data.arrival.preparing
        assert floor(room) == 66.0
        assert room.runtime_data.arrival.to_state() is None  # the main zone saves it

        # either zone reloads: the room still has it, once
        await _reload(hass, main)
        assert window(room) is not None
        assert len(main.runtime_data.arrival._followers) == 1
        await _reload(hass, room)
        assert window(room).latest == window(main).latest
        assert len(main.runtime_data.arrival._followers) == 1

        # cleared once, too
        await _action(house, main, "clear_arrival_window")
        assert window(room) is None
        await house.advance(minutes=10)
        assert floor(room) < 65.0

        # a disabled main zone no longer speaks for the room; the link comes back with it
        now = dt_util.now()
        await _action(house, main, "set_arrival_window", earliest=now, latest=now + timedelta(hours=3))
        assert window(room) is not None
        await hass.config_entries.async_set_disabled_by(main.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        assert window(room) is None
        await hass.config_entries.async_set_disabled_by(main.entry_id, None)
        await hass.async_block_till_done()
        assert window(main) is not None and window(room) is not None

        # a room with its own home/away keeps its own plans
        await _link(hass, room, linked_main_zone=main.entry_id, linked_follow_occupancy=False)
        assert window(room) is None
        assert main.runtime_data.arrival._followers == []
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
