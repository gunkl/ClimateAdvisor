"""Issue #1986: a linked room does not count on heating the main zone will not give.

Occupant view: the main zone usually heats all day. Nobody is home now. Whether its thermostat is completely off, held
at the lowest safe temperature or on Away temperatures the house is still far above, the room's forecast must not have
warmth coming through the wall from a system that is not running.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from tests_ha.test_linked_order_1986 import _linked_home

_VAC = "input_boolean.vacation"


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize("strategy", ["full_off_away_vacation", "off_away_vacation", "setback"])
async def test_the_room_forecast_leaves_out_heating_the_main_zone_will_not_give(make_house, units, strategy) -> None:
    house, sim, room = await _linked_home(make_house, units)
    hass, main = house.hass, house.ca_entry
    try:
        hass.states.async_set(_VAC, "off")
        for entry in (main, room):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "vacation_toggle_entity": _VAC, "safety_heat": 45.0}
            )
        hass.config_entries.async_update_entry(main, data={**main.data, "away_strategy_main": strategy})
        for entry in (main, room):
            assert await hass.config_entries.async_reload(entry.entry_id)
        await house.advance(minutes=20)
        coordinator = room.runtime_data
        now = dt_util.now()
        rows = [
            {"ts": (now - timedelta(minutes=10 * i)).isoformat(), "near_f": 70.0, "near_u": 0.6}
            for i in range(300, 0, -1)
        ]
        coordinator._chart_log.raw_entries = lambda: rows
        home = coordinator._neighbour_forecast(dt_util.now())
        assert home is not None and max(home.usual) == pytest.approx(0.6)

        hass.states.async_set(_VAC, "on")
        await house.advance(minutes=20)
        assert main.runtime_data._occupancy_mode == "vacation"
        near = coordinator._neighbour_forecast(dt_util.now())
        assert near is not None and max(near.usual) == pytest.approx(0.6)
        start = dt_util.now().timestamp()
        shares = [near.at(start + 1800 * i)[1] for i in range(6)]
        assert shares == [0.0] * 6, (strategy, near.can, near.band[:2], near.path[:2])
        if strategy == "full_off_away_vacation":
            assert "heat" not in near.can
    finally:
        del coordinator._chart_log.raw_entries
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
