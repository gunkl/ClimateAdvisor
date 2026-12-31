"""An assistant that may not see a zone does not hear its name from another one (Issues #1864, #1986)."""

from __future__ import annotations

import json

import pytest
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity

from custom_components.climate_advisor import i18n, llm
from tests_ha.house.builder import CLIMATE_ENTITY
from tests_ha.test_assistant_helper_1864 import DESCRIBE, _call, _house, _ours
from tests_ha.test_linked_zones_1986 import _link
from tests_ha.test_zone_param_1418 import _add_zone

pytestmark = pytest.mark.house
ROOM = "Emma Bedroom"


@pytest.mark.parametrize("hide", ["room", "main"])
async def test_a_linked_zone_that_is_not_exposed_is_not_named(make_house, monkeypatch, hide):
    house = await _house(make_house)
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, ROOM, 66.0, 78.0)
    try:
        await _link(hass, room, linked_main_zone=main.entry_id)
        await house.advance(minutes=5)
        gone, kept = (room, main) if hide == "room" else (main, room)
        said = i18n.Msg("status.hold.linked_first", zone=gone.title, family="heat")
        coord = llm.zone_registry.get_coordinator(hass, kept.entry_id)
        monkeypatch.setattr(coord.target_band, "linked_note", lambda: (said.key, dict(said.params)))
        coord.data = {**coord.data, "automation_status": i18n.render_en(said)}
        climate = {room.entry_id: room.data["climate_entity"], main.entry_id: CLIMATE_ENTITY}
        async_expose_entity(hass, "conversation", climate[kept.entry_id], True)
        tools, _ = await _ours(hass, "assist")

        async_expose_entity(hass, "conversation", climate[gone.entry_id], True)
        both = json.dumps((await _call(hass, tools[DESCRIBE])).data, default=str)
        assert gone.title in both and '"right_now"' in both

        async_expose_entity(hass, "conversation", climate[gone.entry_id], False)
        data = (await _call(hass, tools[DESCRIBE])).data
        text = json.dumps(data, default=str)
        (zone,) = data["zones"]
        assert zone["zone"] == kept.title
        assert f'"{gone.title}"' not in text and f"{gone.title} heats" not in text
        linked = zone["linked_zones"]
        assert not {"rooms", "main_zone", "right_now"} & set(linked) and linked
        assert "Another zone heats first" in text

        unknown = str((await _call(hass, tools[DESCRIBE], zone="nope")).data)
        assert kept.title in unknown and gone.title not in unknown
    finally:
        await hass.config_entries.async_unload(room.entry_id)
        await hass.config_entries.async_unload(sim.entry_id)
