"""Issue #1986: linking a room zone to a main zone, on real loaded zones and the real Configure flow.

Occupant view: link the bedroom's zone to the main zone and it goes away, on vacation and into high-cost hours with the
house. Change or remove the main zone and the bedroom keeps working, on its own settings again if the main zone is gone.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.climate_advisor.const import DOMAIN
from custom_components.climate_advisor.linked_zones import LINK_KEYS
from custom_components.climate_advisor.linked_zones_live import removed_issue_id
from custom_components.climate_advisor.llm import _describe
from tests_ha.test_zone_param_1418 import _add_zone

SCHEDULE = {"name": "Peak", "days": ["mon"], "start": "16:00", "end": "21:00", "enabled": True}


async def _reload(hass, entry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def _link(hass, room, **values) -> None:
    menu = await hass.config_entries.options.async_init(room.entry_id)
    assert "linked_zone" in menu["menu_options"]
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "linked_zone"})
    assert form["type"] is FlowResultType.FORM
    done = await hass.config_entries.options.async_configure(form["flow_id"], values)
    assert done["type"] is FlowResultType.MENU
    hass.config_entries.options.async_abort(done["flow_id"])
    await _reload(hass, room)


async def test_a_linked_room_follows_its_main_zone_and_survives_losing_it(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=70.0)
    hass, main = house.hass, house.ca_entry
    menu = await hass.config_entries.options.async_init(main.entry_id)
    assert "linked_zone" not in menu["menu_options"]  # one zone: nothing to link to
    hass.config_entries.options.async_abort(menu["flow_id"])
    sim, room = await _add_zone(hass, house, "Bedroom", 66.0, 78.0)
    try:
        hass.states.async_set("input_boolean.house", "off")
        hass.states.async_set("input_boolean.bedroom", "on")
        await hass.async_block_till_done()
        hass.config_entries.async_update_entry(
            main, data={**main.data, "home_toggle_entity": "input_boolean.house", "schedules": [SCHEDULE]}
        )
        hass.config_entries.async_update_entry(room, data={**room.data, "home_toggle_entity": "input_boolean.bedroom"})
        await _reload(hass, main)
        await _reload(hass, room)
        assert room.runtime_data._occupancy_mode == "home"

        await _link(hass, room, linked_main_zone=main.entry_id)
        assert {k: room.data[k] for k in LINK_KEYS} == {
            "linked_main_zone": main.entry_id,
            "linked_follow_occupancy": True,
            "linked_follow_high_cost": True,
            "linked_heating_order": "together",
            "linked_cooling_order": "together",
            "linked_turns_when_home": False,
        }
        live = room.runtime_data
        assert live.config["home_toggle_entity"] == "input_boolean.house"
        assert live.config["schedules"] == [SCHEDULE]
        assert live._occupancy_mode == "away"
        assert live.config["comfort_heat"] == 66.0
        assert room.data["home_toggle_entity"] == "input_boolean.bedroom"  # the room's own setting is kept
        assert "linked_zone" not in (await hass.config_entries.options.async_init(main.entry_id))["menu_options"]
        assert _describe(hass, room)["linked_zones"]["main_zone"] == main.title
        assert _describe(hass, main)["linked_zones"] == {
            "rooms": ["Bedroom"],
            "house_heating": "Each zone by its own order",
        }

        # the main zone's toggle changes: the running room takes it over without its own reload
        hass.states.async_set("input_boolean.other", "on")
        hass.config_entries.async_update_entry(main, data={**main.data, "home_toggle_entity": "input_boolean.other"})
        await _reload(hass, main)
        assert room.runtime_data is live
        assert live.config["home_toggle_entity"] == "input_boolean.other"
        assert live._occupancy_mode == "home"

        # disabled: the room's own settings, and the link comes back with the main zone
        await hass.config_entries.async_set_disabled_by(main.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        assert live.config["home_toggle_entity"] == "input_boolean.bedroom"
        assert not live.config.get("schedules")
        await hass.config_entries.async_set_disabled_by(main.entry_id, None)
        await hass.async_block_till_done()
        assert live.config["home_toggle_entity"] == "input_boolean.other"

        # deleted: an ordinary zone again, with a notice that goes when the zone is linked anew or removed
        await hass.config_entries.async_remove(main.entry_id)
        await hass.async_block_till_done()
        assert not set(LINK_KEYS) & set(room.data)
        assert not set(LINK_KEYS) & set(room.runtime_data.config)
        assert room.runtime_data.config["home_toggle_entity"] == "input_boolean.bedroom"
        issue = ir.async_get(hass).async_get_issue(DOMAIN, removed_issue_id(room.entry_id))
        assert issue is not None
        assert issue.translation_placeholders["zone"] == "Bedroom"
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()


async def test_unlinking_saves_nothing(make_house) -> None:
    house = await make_house(units="metric", profile="scripted", initial_indoor_f=70.0)
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, "Bedroom", 66.0, 78.0)
    try:
        before = dict(room.data)
        await _link(hass, room, linked_main_zone=main.entry_id, linked_follow_high_cost=False)
        assert room.data["linked_follow_high_cost"] is False
        await _link(hass, room)
        assert dict(room.data) == before
        assert "linked_zones" not in _describe(hass, room)
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
