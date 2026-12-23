"""Issue #1986: linked zones take turns running alone, on two loaded zones.

Occupant view: with "Take Turns While Home" on, one of the two devices runs alone for an hour while the other holds a
few degrees back; then both heat as usual, and after a pause it is the other one's turn. Off again, nobody holds back.
"""

from __future__ import annotations

import pytest

from custom_components.climate_advisor.llm import _describe
from tests_ha.test_linked_order_1986 import _floor
from tests_ha.test_linked_zones_1986 import _link
from tests_ha.test_zone_param_1418 import _add_zone


async def _until(house, condition, minutes: int) -> int:
    """Advance until ``condition`` holds; the minutes it took."""
    for minute in range(minutes):
        if condition():
            return minute
        await house.advance(minutes=1)
    raise AssertionError(f"not within {minutes} minutes")


@pytest.mark.parametrize("units", ["us", "metric"])
async def test_each_device_gets_its_hour_alone_and_nobody_holds_back_after(make_house, units) -> None:
    # both zones are a little below their targets: each needs heat, neither is far off
    house = await make_house(
        units=units, profile="scripted", initial_indoor_f=66.0, ca_config={"comfort_heat": 66.4, "comfort_cool": 78.0}
    )
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, "Bedroom", 66.4, 78.0)
    try:
        await _link(hass, room, linked_main_zone=main.entry_id)
        await house.advance(minutes=12)
        assert not main.runtime_data.linked_group.group.turn  # someone is home: no turns by default
        own = {main: _floor(main), room: _floor(room)}

        await _link(hass, room, linked_main_zone=main.entry_id, linked_turns_when_home=True)
        group = main.runtime_data.linked_group.group
        ran = []
        for _turn in range(2):
            await _until(house, lambda: group.turn is not None, 80)
            alone = main if group.turn.zone == main.entry_id else room
            waits = room if alone is main else main
            ran.append(alone)
            await house.advance(minutes=5)  # the first turn begins while the room's zone is still settling from its reload
            assert _floor(alone) == own[alone]
            assert _floor(waits) == pytest.approx(own[waits] - 3.0)
            assert "learn" in _describe(hass, waits)["linked_zones"]["right_now"]
            assert "right_now" not in _describe(hass, alone)["linked_zones"]
            took = await _until(house, lambda: group.turn is None, 70)
            assert 50 <= took <= 60
            await house.advance(minutes=1)
            assert (_floor(main), _floor(room)) == (own[main], own[room])
        assert set(ran) == {main, room}

        await _link(hass, room, linked_main_zone=main.entry_id, linked_turns_when_home=False)
        await house.advance(minutes=90)
        assert main.runtime_data.linked_group.group.turn is None
        assert (_floor(main), _floor(room)) == (own[main], own[room])
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
