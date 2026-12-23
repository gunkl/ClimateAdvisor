"""Issue #1986: what heats the house and who goes first, on two loaded zones and their real selectors.

Occupant view: with the bedroom's zone linked to the main zone, one selector on the main zone decides whether the main
equipment heats the house or the rooms heat themselves. When the bedroom's own heater drops off the network, the main
equipment heats the whole house until it is back, and Status and a notice say so.
"""

from __future__ import annotations

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_conversion import TemperatureConverter

from custom_components.climate_advisor.const import DOMAIN
from custom_components.climate_advisor.llm import _describe
from tests_ha.test_linked_zones_1986 import _link, _reload
from tests_ha.test_zone_param_1418 import _add_zone


def _selector(hass, entry, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_{key}")


async def _choose(house, entity: str, option: str) -> None:
    await house.hass.services.async_call(
        "select", "select_option", {"entity_id": entity, "option": option}, blocking=True
    )
    await house._drain()


def _floor(entry) -> float:
    """The heating temperature the zone answers with, checked against what its thermostat was really set to."""
    coordinator = entry.runtime_data
    floor = coordinator.automation_engine._resolved_comfort_band(coordinator.current_classification).floor
    state = coordinator.hass.states.get(entry.data["climate_entity"])
    if state.state == "heat":
        unit = coordinator.hass.config.units.temperature_unit
        sent = TemperatureConverter.convert(state.attributes["temperature"], unit, "°F")
        assert sent == pytest.approx(floor, abs=0.6), (entry.title, sent, floor)
    return floor


async def _linked_home(make_house, units: str):
    house = await make_house(units=units, profile="scripted", initial_indoor_f=66.0)
    sim, room = await _add_zone(house.hass, house, "Bedroom", 68.0, 78.0)
    house.hass.config_entries.async_update_entry(
        house.ca_entry,
        data={**house.ca_entry.data, "backup_takeover_delay_seconds": 600, "switch_back_delay_seconds": 600},
    )
    await _link(house.hass, room, linked_main_zone=house.ca_entry.entry_id)
    await house.advance(minutes=12)
    return house, sim, room


@pytest.mark.parametrize("units", ["us", "metric"])
async def test_the_rooms_heat_themselves_until_a_room_heater_drops_out(make_house, units) -> None:
    house, sim, room = await _linked_home(make_house, units)
    hass, main = house.hass, house.ca_entry
    try:
        house_choice = _selector(hass, main, "linked_house_heating")
        assert house_choice is not None
        assert hass.states.get(house_choice).state == "each_zone"
        assert _selector(hass, main, "linked_heating_order") is None
        assert _selector(hass, room, "linked_house_heating") is None
        assert _selector(hass, room, "linked_heating_order") is not None
        own_main, own_room = _floor(main), _floor(room)

        await _choose(house, house_choice, "rooms")
        await house.advance(minutes=6)
        assert main.data["linked_house_heating"] == "rooms"
        assert _floor(main) < own_main - 5
        assert _floor(room) == own_room
        assert "heat themselves" in _describe(hass, main)["linked_zones"]["right_now"]
        assert "right_now" not in _describe(hass, room)["linked_zones"]

        # the bedroom's heater is gone: nothing during the wait, then the main zone heats the house again
        climate = room.data["climate_entity"]
        device = hass.data["entity_components"]["climate"].get_entity(climate)
        device._attr_available = False
        device.async_write_ha_state()
        await house.advance(minutes=8)
        assert _floor(main) < own_main - 5
        await house.advance(minutes=4)
        assert _floor(main) == own_main
        assert "Bedroom is not responding" in _describe(hass, main)["linked_zones"]["right_now"]
        told = [n.data.get("message", "") for n in house.notifications]
        assert len([m for m in told if "Bedroom is not responding" in m and "whole house" in m]) == 1

        device._attr_available = True
        device.async_write_ha_state()
        await house.advance(minutes=8)
        assert _floor(main) == own_main  # not before it has answered for the whole wait
        await house.advance(minutes=6)
        assert _floor(main) < own_main - 5

        await _choose(house, house_choice, "main_zone")
        await house.advance(minutes=1)
        assert _floor(main) == own_main
        assert _floor(room) < own_room - 5
        await _choose(house, house_choice, "each_zone")
        await house.advance(minutes=1)
        assert (_floor(main), _floor(room)) == (own_main, own_room)
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert _selector(hass, main, "linked_house_heating") is None  # no rooms left: the selector goes too


async def test_the_zone_that_waits_stays_a_degree_cooler_and_unlinking_ends_it(make_house) -> None:
    house, sim, room = await _linked_home(make_house, "us")
    hass, main = house.hass, house.ca_entry
    try:
        own = _floor(room)
        await _choose(house, _selector(hass, room, "linked_heating_order"), "main_first")
        assert room.data["linked_heating_order"] == "main_first"
        await house.advance(minutes=1)
        assert _floor(room) in (own, own - 1.0)
        assert _floor(room) == own - 1.0
        await house.advance(minutes=65)  # still cold after an hour: it joins in
        assert _floor(room) == own

        await _link(hass, room)
        assert _selector(hass, room, "linked_heating_order") is None
        assert _selector(hass, main, "linked_house_heating") is None
        assert "linked_heating_order" not in room.data
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()


async def test_the_house_heating_page_saves_the_choice_without_a_reload(make_house) -> None:
    house, sim, room = await _linked_home(make_house, "us")
    hass, main = house.hass, house.ca_entry
    try:
        live = main.runtime_data
        menu = await hass.config_entries.options.async_init(main.entry_id)
        assert "linked_house" in menu["menu_options"]
        assert "linked_zone" not in menu["menu_options"]
        form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "linked_house"})
        done = await hass.config_entries.options.async_configure(
            form["flow_id"],
            {"linked_house_heating": "main_zone", "backup_takeover_delay_seconds": 5, "backup_takeover": "never"},
        )
        hass.config_entries.options.async_abort(done["flow_id"])
        await hass.async_block_till_done()
        assert main.runtime_data is live
        assert main.data["linked_house_heating"] == "main_zone"
        assert main.data["backup_takeover_delay_seconds"] == 300
        assert live.linked_setting("linked_house_heating") == "main_zone"
        assert hass.states.get(_selector(hass, main, "linked_house_heating")).state == "main_zone"
        await _reload(hass, main)
        assert _floor(room) < 60
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
