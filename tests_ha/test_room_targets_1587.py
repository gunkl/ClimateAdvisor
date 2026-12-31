"""Issue #1587 (Release 5, step 1): the new room and zone settings, driven through Home Assistant's real options flow.

Occupant view: in Configure -> Rooms the owner gives the bedroom a target offset of -2 °F, high priority, an "In use"
signal (its motion sensor) and a balancing signal; a -5 °F offset warns once that one thermostat serves every room and
Submit again keeps it. In a Celsius house the offset is shown and saved as a difference (-1.1 °C is -2 °F, not a
temperature). "Room settings" at the end of the rooms list holds the empty room margin and, for a forced-air thermostat
with fan modes, the blower balancing switches. A room saved before (steering "while in use" on its occupancy sensor)
shows that sensor as its In use signal and keeps steering on it; saving it writes both keys, so an older release still
steers after a downgrade. Nothing in how the house is run changes in this release. ``check_setup`` re-checks large
offsets, and the Rooms panel endpoint carries each room's settings.

Real Home Assistant: the FlowManager, schema and selector validation (voluptuous fills the defaults), the config entry,
the loaded zone (house fixture), the steering engine, the assistant tools and the HTTP view.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.components.llm import async_get_tools
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

from tests_ha.house.builder import CLIMATE_ENTITY

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
BEDROOM = "sensor.bedroom_temperature"
OFFICE = "sensor.office_temperature"
MOTION = "binary_sensor.bedroom_motion"
GUESTS = "input_boolean.guests_away"
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}
_TEMP_C = {"unit_of_measurement": "°C", "device_class": "temperature"}
ROOM_ID = "a" * 32


async def _house(make_house, *, units: str = "us", **ca_config: Any):
    temps = (
        {MAIN: "72.0", BEDROOM: "68.5", OFFICE: "71.2"}
        if units == "us"
        else {MAIN: "22", BEDROOM: "20.5", OFFICE: "21.8"}
    )
    house = await make_house(
        units=units,
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={**temps, MOTION: "off", GUESTS: "off"},
        ca_config={"indoor_temp_source": "sensor", "indoor_temp_entity": MAIN, **ca_config},
    )
    attrs = _TEMP_F if units == "us" else _TEMP_C
    for entity_id in temps:
        house.hass.states.async_set(entity_id, house.hass.states.get(entity_id).state, attrs)
    house.hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    return house


async def _open_rooms(house):
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "rooms"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "rooms", result
    return result


async def _pick(house, result, manage: str):
    return await house.hass.config_entries.options.async_configure(result["flow_id"], {"room_manage": manage})


async def _submit(house, result, data: dict[str, Any]):
    return await house.hass.config_entries.options.async_configure(result["flow_id"], data)


def _key(result, name: str):
    return next(k for k in result["data_schema"].schema if str(k) == name)


def _fields(result) -> set[str]:
    return {str(k) for k in result["data_schema"].schema}


def _rooms(house) -> list[dict[str, Any]]:
    return list(house.ca_entry.data.get("rooms", []))


async def test_a_new_room_with_every_default_stores_no_new_field(make_house) -> None:
    house = await _house(make_house)
    result = await _open_rooms(house)
    assert [o["value"] for o in result["data_schema"].schema[_key(result, "room_manage")].config["options"]] == [
        "add_new",
        "zone_settings",
    ]
    form = await _pick(house, result, "add_new")
    assert {"room_target_offset", "room_priority", "room_in_use", "room_balance", "room_balance_entity"} <= _fields(
        form
    )
    assert "room_occupancy" not in _fields(form), "one In use picker replaces the steering occupancy picker"
    offset = form["data_schema"].schema[_key(form, "room_target_offset")]
    assert offset.config["unit_of_measurement"] == "°F"
    assert "min" not in offset.config and "max" not in offset.config, "no limit on the offset"
    result = await _submit(house, form, {"room_name": "Office", "room_sensor": OFFICE})
    assert result["step_id"] == "rooms"
    (room,) = _rooms(house)
    assert set(room) == {"id", "name", "sensor"}, "defaults (offset 0, normal, balancing on) are not stored"


async def test_the_fields_are_saved_and_a_large_offset_warns_once(make_house) -> None:
    house = await _house(make_house)
    result = await _pick(house, await _open_rooms(house), "add_new")
    room = {
        "room_name": "Bedroom",
        "room_sensor": BEDROOM,
        "room_target_offset": -5.0,
        "room_priority": "high",
        "room_in_use": MOTION,
        "room_balance": False,
        "room_balance_entity": GUESTS,
    }
    result = await _submit(house, result, room)
    assert result["step_id"] == "rooms_add"
    assert result["errors"] == {"room_target_offset": "room_offset_large_warning"}
    assert "rooms" not in house.ca_entry.data, "the warning saves nothing"
    result = await _submit(house, result, room)  # Submit again keeps it
    assert result["step_id"] == "rooms"
    (saved,) = _rooms(house)
    assert {k: saved[k] for k in ("target_offset", "priority", "in_use_entity", "balance", "balance_entity")} == {
        "target_offset": -5.0,
        "priority": "high",
        "in_use_entity": MOTION,
        "balance": False,
        "balance_entity": GUESTS,
    }
    assert "occupancy_entity" not in saved, "advice only: nothing for steering"
    result = await _pick(house, result, saved["id"])
    with pytest.raises(InvalidData):  # the priority selector refuses anything else
        await _submit(house, result, {**room, "room_priority": "urgent"})


async def test_a_celsius_offset_is_a_difference_and_does_not_drift(make_house) -> None:
    house = await _house(
        make_house, units="metric", rooms=[{"id": ROOM_ID, "name": "Bedroom", "sensor": BEDROOM, "target_offset": -2.0}]
    )
    result = await _pick(house, await _open_rooms(house), ROOM_ID)
    offset = _key(result, "room_target_offset")
    assert offset.default() == -1.1 and result["data_schema"].schema[offset].config["unit_of_measurement"] == "°C"
    base = {"room_name": "Bedroom", "room_sensor": BEDROOM}
    result = await _submit(house, result, {**base, "room_target_offset": -1.1})
    assert _rooms(house)[0]["target_offset"] == -2.0, "untouched: the stored °F is kept"
    result = await _submit(house, await _pick(house, result, ROOM_ID), {**base, "room_target_offset": -1.5})
    assert _rooms(house)[0]["target_offset"] == -2.7, "a difference: scaled by 9/5, no 32 added"
    result = await _submit(house, await _pick(house, result, ROOM_ID), {**base, "room_target_offset": 2.0})
    assert result["errors"] == {"room_target_offset": "room_offset_large_warning"}, "2 °C is large"


async def test_an_occupancy_room_saved_before_keeps_steering_and_writes_both_keys(make_house) -> None:
    old = {
        "id": ROOM_ID,
        "name": "Bedroom",
        "sensor": BEDROOM,
        "drives": "heat",
        "when": "occupancy",
        "occupancy_entity": MOTION,
        "from_a_later_release": {"x": 1},
    }
    house = await _house(make_house, rooms=[old])
    engine = house.coordinator.automation_engine
    now = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)
    assert engine.steering._room_is_active(old, now) is False
    house.hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    assert engine.steering._room_is_active(old, now) is True, (
        "read-time fallback: the occupancy sensor is the In use signal"
    )

    result = await _pick(house, await _open_rooms(house), ROOM_ID)
    assert result["data_schema"].schema and _key(result, "room_in_use").description["suggested_value"] == MOTION
    result = await _submit(
        house,
        result,
        {
            "room_name": "Bedroom",
            "room_sensor": BEDROOM,
            "room_drives": "heat",
            "room_when": "occupancy",
            "room_in_use": MOTION,
        },
    )
    assert result["step_id"] == "rooms"
    (room,) = _rooms(house)
    assert room["in_use_entity"] == MOTION
    assert room["occupancy_entity"] == MOTION, "still written: an older release keeps steering after a downgrade"
    assert room["from_a_later_release"] == {"x": 1}, "unknown fields are kept"
    assert engine.steering._room_is_active(room, now) is True
    # A room saved by this release alone (no occupancy_entity) is read through in_use_entity.
    newer = {k: v for k, v in room.items() if k != "occupancy_entity"}
    house.hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    assert engine.steering._room_is_active(newer, now) is False


async def test_room_settings_converts_and_hides_the_blower_without_fan_modes(make_house) -> None:
    house = await _house(make_house, units="metric", rooms=[{"id": ROOM_ID, "name": "Bedroom", "sensor": BEDROOM}])
    hass = house.hass
    state = hass.states.get(CLIMATE_ENTITY)
    hass.states.async_set(CLIMATE_ENTITY, state.state, {**state.attributes, "fan_modes": ["auto", "on"]})
    result = await _pick(house, await _open_rooms(house), "zone_settings")
    assert result["step_id"] == "rooms_settings"
    assert _fields(result) == {
        "room_idle_margin_f",
        "blower_balance_learning",
        "blower_balance_runs",
        "blower_balance_start_spread_f",
        "blower_trials_when_home",
    }
    assert _key(result, "room_idle_margin_f").default() == 1.1  # 2 °F shown as a Celsius difference
    result = await _submit(
        house,
        result,
        {
            "room_idle_margin_f": 1.1,
            "blower_balance_learning": False,
            "blower_balance_runs": True,
            "blower_balance_start_spread_f": 2.0,
            "blower_trials_when_home": True,
        },
    )
    assert result["step_id"] == "rooms"
    data = house.ca_entry.data
    assert data["room_idle_margin_f"] == 2.0 and data["blower_balance_start_spread_f"] == 3.6
    assert data["blower_balance_learning"] is False and data["blower_trials_when_home"] is True

    result = await _pick(house, result, "zone_settings")
    with pytest.raises(InvalidData):  # below the 0.5 °F (0.3 °C) floor
        await _submit(house, result, {"room_idle_margin_f": 0.1})

    hass.states.async_set(CLIMATE_ENTITY, state.state, {**state.attributes, "fan_modes": []})
    result = await _pick(house, await _open_rooms(house), "zone_settings")
    assert _fields(result) == {"room_idle_margin_f"}, "no fan modes: no blower balancing"


async def test_check_setup_and_the_rooms_endpoint_show_the_settings(make_house, hass_client, hass_admin_user) -> None:
    rooms = [
        {"id": ROOM_ID, "name": "Bedroom", "sensor": BEDROOM, "target_offset": -5.0, "priority": "high"},
        {"id": "b" * 32, "name": "Office", "sensor": OFFICE, "when": "occupancy", "occupancy_entity": MOTION},
    ]
    house = await _house(make_house, rooms=rooms)
    hass = house.hass
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    ctx = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
    tools = {t.name: t for t in (await async_get_tools(hass, ctx, "homeassistant")).tools}
    check = tools["climate_advisor__check_setup"]
    out = await check.async_call(hass, llm.ToolInput(tool_name=check.name, tool_args={}), ctx)
    (zone,) = out.data["zones"]
    (problem,) = [p for p in zone["problems"] if p.get("check") == "room_offset_large_warning"]
    assert problem["room"] == "Bedroom" and problem["setting"] == "room_target_offset"

    refresh = await hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/app")
    client = await hass_client(hass.auth.async_create_access_token(refresh))
    resp = await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})
    assert resp.status == 200
    bedroom, office = (await resp.json())["rooms"]
    assert bedroom["settings"] == {
        "target_offset": -5.0,
        "priority": "high",
        "in_use_entity": None,
        "balance": True,
        "balance_entity": None,
    }
    assert office["settings"]["in_use_entity"] == MOTION, "the occupancy sensor reads as the In use signal"
