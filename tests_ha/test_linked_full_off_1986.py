"""Issue #1986 with #1985: a thermostat set to completely off while nobody is home stays off in a linked home.

Occupant view: the main thermostat is completely off on vacation. No house-wide heating choice and no missing room
heater starts it, nobody is told that it heats the house, and the rooms heat themselves instead of waiting for it.
"""

from __future__ import annotations

import pytest

from tests_ha.test_linked_order_1986 import _choose, _linked_home, _selector

_VAC = "input_boolean.vacation"


def _starts(house, climate: str, since: int) -> list:
    return [
        c
        for c in house.calls[since:]
        if c.domain == "climate"
        and c.service in ("set_hvac_mode", "set_temperature", "turn_on")
        and climate in str(c.data.get("entity_id"))
        and c.data.get("hvac_mode") != "off"
    ]


@pytest.mark.parametrize("units", ["us", "metric"])
async def test_a_completely_off_main_thermostat_stays_off_whatever_the_house_choice(make_house, units) -> None:
    house, sim, room = await _linked_home(make_house, units)
    hass, main = house.hass, house.ca_entry
    try:
        climate = main.data["climate_entity"]
        hass.states.async_set(_VAC, "on")
        for entry in (main, room):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "vacation_toggle_entity": _VAC, "safety_heat": 45.0}
            )
        hass.config_entries.async_update_entry(
            main,
            data={**main.data, "away_strategy_main": "full_off_away_vacation", "backup_takeover": "immediate"},
        )
        for entry in (main, room):
            assert await hass.config_entries.async_reload(entry.entry_id)
        await house.advance(minutes=20)
        assert main.runtime_data._occupancy_mode == "vacation"
        assert main.runtime_data.automation_engine.full_off_now() == {climate}
        assert hass.states.get(climate).state == "off"
        mark, told = len(house.calls), len(house.notifications)

        def room_floor() -> float:
            coordinator = room.runtime_data
            return coordinator.automation_engine._resolved_comfort_band(coordinator.current_classification).floor

        own = room_floor()
        choice = _selector(hass, main, "linked_house_heating")
        for option in ("main_zone", "each_zone", "rooms"):
            await _choose(house, choice, option)
            await house.advance(minutes=15)
            assert hass.states.get(climate).state == "off", option
            assert room_floor() == own, option  # the room does not wait for a system that never starts

        device = hass.data["entity_components"]["climate"].get_entity(room.data["climate_entity"])
        device._attr_available = False
        device.async_write_ha_state()
        await house.advance(minutes=30)
        assert hass.states.get(climate).state == "off"
        assert main.runtime_data.linked_group.standing_in == frozenset()
        assert not [n for n in house.notifications[told:] if "whole house" in n.data.get("message", "")]
        assert _starts(house, climate, mark) == []
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
