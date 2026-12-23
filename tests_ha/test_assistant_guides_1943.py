"""Real-HA tests for Issue #1943 steps 2, 3 and 5: the assistant explains how to set up a feature, reads room settings
per room, and check_setup reports the entity settings the health sweep does not watch.

Occupant story: an administrator asks Home Assistant's assistant "How do I configure a fireplace in Climate Advisor?"
and gets the fireplace steps with each setting's own label and help text, then asks "is Climate Advisor set up right?"
after the fireplace's smart plug was removed, and hears that the fireplace signal is gone and where to change it. No
dashboard banner or notification is added for it (the assistant's check only).
"""

from __future__ import annotations

import pytest
from homeassistant.components.llm import async_get_tools
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

pytestmark = pytest.mark.house

CHECK = "climate_advisor__check_setup"
EXPLAIN = "climate_advisor__explain_setting"
ROOM_ID = "a" * 32


def _ctx() -> llm.LLMContext:
    return llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)


async def _tools(make_house):
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass = house.hass
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    result = await async_get_tools(hass, _ctx(), "homeassistant")
    return house, {t.name: t for t in result.tools if t.name.startswith("climate_advisor__")}, result.prompt


async def _call(hass, tool, **args) -> llm.ToolResult:
    out = await tool.async_call(hass, llm.ToolInput(tool_name=tool.name, tool_args=args), _ctx())
    assert isinstance(out, llm.ToolResult)
    return out


async def test_how_do_i_configure_a_fireplace_gets_the_fireplace_guide(make_house) -> None:
    house, tools, prompt = await _tools(make_house)
    hass, entry = house.hass, house.ca_entry
    assert "how to set up a Climate Advisor feature" in prompt
    hass.config_entries.async_update_entry(entry, data={**entry.data, "fireplace_entity": "input_boolean.fire"})
    for question in ("fireplace", "How do I configure a fireplace in Climate Advisor?"):
        result = await _call(hass, tools[EXPLAIN], setting=question)
        assert result.error is not True, result.data
        guide = result.data
        assert guide["feature"] == "fireplace" and guide["what_it_does"] and guide["you_need"]
        first = guide["steps"][0]["settings"][0]
        assert first["setting"] == "fireplace_entity" and first["label"] == "Fireplace On Signal" and first["help"]
        assert "Sensors & Fan" in guide["steps"][0]["where_to_change"]
        (zone,) = guide["zones"]
        assert zone["zone"] == entry.title and zone["current_values"]["fireplace_entity"] == "input_boolean.fire"
        assert guide["doc"].endswith("#fireplace-or-wood-stove-issue-1545")


async def test_a_guide_lists_the_zones_entity_ids_and_the_list_offers_features(make_house) -> None:
    house, tools, _ = await _tools(make_house)
    hass = house.hass
    guide = (await _call(hass, tools[EXPLAIN], setting="temperatures")).data
    comfort = next(e for e in guide["entities"] if e["kind"] == "number" and "heating" in e["name"].lower())
    entity_id = comfort["entity_id"][house.ca_entry.title]
    assert entity_id.startswith("number.") and hass.states.get(entity_id) is not None
    listed = (await _call(hass, tools[EXPLAIN])).data
    assert {"feature": "fireplace", "title": "Fireplace or wood stove"} in listed["features"]
    assert all(s["setting"] not in ("manage", "room_manage", "delete_room") for s in listed["settings"])
    several = (await _call(hass, tools[EXPLAIN], setting="debounce")).data
    assert [m["setting"] for m in several["matches"]][:2] == [
        "sensor_debounce_seconds",
        "welcome_home_debounce_seconds",
    ]
    # a plain question finds its guide; no clear match gives the closest features, not an error
    plain = await _call(hass, tools[EXPLAIN], setting="Can it be warmer in the morning?")
    assert plain.error is not True and plain.data["feature"] == "comfort_periods"
    unclear = await _call(hass, tools[EXPLAIN], setting="kids room should be two degrees cooler")
    assert unclear.error is not True and "Do not guess" in unclear.data["note"]
    assert "rooms" in [f["feature"] for f in unclear.data["closest_features"]]


async def test_a_room_setting_is_read_per_room(make_house) -> None:
    house, tools, _ = await _tools(make_house)
    hass, entry = house.hass, house.ca_entry
    room = {"id": ROOM_ID, "name": "Den", "sensor": "sensor.den_temperature", "target_offset": -2.0, "fireplace": True}
    hass.config_entries.async_update_entry(entry, data={**entry.data, "rooms": [room]})
    data = (await _call(hass, tools[EXPLAIN], setting="room_target_offset")).data
    (zone,) = data["zones"]
    assert zone["current_value"] == {"Den": -2.0} and zone["current_unit"] == "fahrenheit"
    fire_room = (await _call(hass, tools[EXPLAIN], setting="room_fireplace")).data
    assert fire_room["zones"][0]["current_value"] == {"Den": True}


async def test_check_setup_reports_a_missing_fireplace_signal_and_room_sensor(make_house) -> None:
    house, tools, _ = await _tools(make_house)
    hass, entry = house.hass, house.ca_entry
    room = {"id": ROOM_ID, "name": "Den", "sensor": "sensor.den_gone"}
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "fireplace_entity": "switch.fireplace_gone", "rooms": [room]}
    )
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    by_entity = {p.get("entity_id"): p for p in zone["problems"] if p["kind"] == "entity"}
    fire = by_entity["switch.fireplace_gone"]
    assert fire["setting"] == "fireplace_entity" and fire["status"] == "missing"
    assert "Fireplace On Signal" in fire["problem"] and "Sensors & Fan" in fire["where_to_change"]
    den = by_entity["sensor.den_gone"]
    assert den["room"] == "Den" and den["setting"] == "room_sensor"
    # the assistant's check only: the zone's own health sweep (dashboard banner, notifications) does not see them
    from custom_components.climate_advisor import entity_health

    swept = {i.entity_id for i in entity_health.run_entity_health_sweep(hass, dict(entry.data))}
    assert not swept & {"switch.fireplace_gone", "sensor.den_gone"}
