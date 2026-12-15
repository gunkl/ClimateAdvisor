"""Issue #1353 (R3a PR 1): Configure → Rooms, driven through Home Assistant's real options flow.

Occupant view: the owner opens the zone's Configure menu, picks Rooms and adds "Office" with its temperature
sensor. Later they rename it and point it at another sensor, and finally delete it. Each mistake is caught on the
form with a message: no sensor, a sensor that is not a temperature (a humidity sensor), the zone's main indoor
sensor, the thermostat's own temperature sensor, a sensor another room uses, a name another room has. A bedroom
temperature sensor can be a room (the sleep-sensor handover is in ``test_room_steering_1353.py``). At 10 rooms
"Add a room" is gone and the form says why. Saving a room changes nothing in the running zone until it reloads: the
save raises the "reload needed" repair (PR 3 of #1353 made the zone read the rooms) and does not reload by itself.
A zone saved
before rooms existed, or one whose rooms carry a field from a later release, still loads.

Real Home Assistant: the FlowManager, schema and selector validation, the entity and device registries (the
thermostat's own sensor is found through them), the issue registry and the loaded zone (house fixture).
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.climate_advisor.rooms import MAX_ROOMS
from tests_ha.house.builder import CA_DOMAIN, SIM_DOMAIN

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
BEDROOM = "sensor.bedroom_temperature"
OFFICE = "sensor.office_temperature"
STUDY = "sensor.study_temperature"
NO_CLASS = "sensor.den_reading"  # a numeric reading in °F with no device class
HUMIDITY = "sensor.office_humidity"
OUTDOOR = "sensor.porch_temperature"
_TEMP = {"unit_of_measurement": "°F", "device_class": "temperature"}


async def _house(make_house, **ca_config):
    house = await make_house(
        units="us",
        profile="scripted",
        initial_indoor_f=72.0,
        sim_config={"companion_sensor": True},  # the thermostat's own finer temperature sensor, on its device
        extra_states={
            MAIN: "72.0",
            BEDROOM: "68.5",
            OFFICE: "71.2",
            STUDY: "70.4",
            NO_CLASS: "69.0",
            HUMIDITY: "41",
            OUTDOOR: "40.0",
        },
        ca_config={
            "indoor_temp_source": "sensor",
            "indoor_temp_entity": MAIN,
            # Issue #1353 step 4 (owner decision 2026-12-08): a saved sleep sensor now becomes the zone's bedroom room
            # at setup (tests_ha/test_room_steering_1353.py); these form tests start from a zone without one, so the
            # bedroom sensor is just a temperature sensor here.
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": OUTDOOR,
            **ca_config,
        },
    )
    hass = house.hass
    for entity_id in (MAIN, BEDROOM, STUDY, OUTDOOR):
        hass.states.async_set(entity_id, hass.states.get(entity_id).state, _TEMP)
    hass.states.async_set(OFFICE, "71.2", {**_TEMP, "friendly_name": "Office temperature"})
    hass.states.async_set(NO_CLASS, "69.0", {"unit_of_measurement": "°F"})
    hass.states.async_set(HUMIDITY, "41", {"unit_of_measurement": "%", "device_class": "humidity"})
    return house


def _companion(house) -> str:
    entity_id: str = house.hass.data[SIM_DOMAIN][house.sim_entry.entry_id]["companion_entity"].entity_id
    assert house.hass.states.get(entity_id) is not None
    return entity_id


async def _open_rooms(house):
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    assert result["type"] is FlowResultType.MENU, result
    assert "rooms" in result["menu_options"]
    result = await options.async_configure(result["flow_id"], {"next_step_id": "rooms"})
    _form(result, "rooms")
    return result


def _form(result, step_id: str) -> None:
    assert result["type"] is FlowResultType.FORM, result
    assert result["step_id"] == step_id, result


def _choices(result) -> list[str]:
    field = next(k for k in result["data_schema"].schema if str(k) == "room_manage")
    return [o["value"] for o in result["data_schema"].schema[field].config["options"]]


async def _submit_room(house, result, manage: str, room: dict):
    options = house.hass.config_entries.options
    result = await options.async_configure(result["flow_id"], {"room_manage": manage})
    _form(result, "rooms_add" if manage == "add_new" else "rooms_edit")
    return await options.async_configure(result["flow_id"], room)


def _labels(result) -> list[str]:
    field = next(k for k in result["data_schema"].schema if str(k) == "room_manage")
    return [o["label"] for o in result["data_schema"].schema[field].config["options"]]


def _reload_issue(house):
    return ir.async_get(house.hass).async_get_issue(CA_DOMAIN, f"reload_needed_{house.ca_entry.entry_id}")


async def test_add_edit_delete_a_room_asks_for_a_reload_but_does_not_reload(make_house) -> None:
    house = await _house(make_house)
    assert "rooms" not in house.ca_entry.data, "a zone from before rooms stores nothing"
    coordinator = house.ca_entry.runtime_data

    result = await _open_rooms(house)
    assert _choices(result) == ["add_new", "zone_settings"]  # #1587: Room settings is always last
    assert result["description_placeholders"] == {"count": "0", "max": str(MAX_ROOMS), "notice": ""}
    result = await _submit_room(house, result, "add_new", {"room_name": "  Office ", "room_sensor": OFFICE})
    _form(result, "rooms")  # back at the list
    (room,) = house.ca_entry.data["rooms"]
    assert set(room) == {"id", "name", "sensor"}
    assert room["name"] == "Office" and room["sensor"] == OFFICE
    assert len(room["id"]) == 32 and int(room["id"], 16) >= 0
    assert _choices(result) == [room["id"], "add_new", "zone_settings"]
    assert _labels(result)[0] == "Office — Office temperature", "the sensor's friendly name, not its entity id"

    # A later release stored a field this form does not show; an edit keeps it and keeps the id.
    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "rooms": [{**room, "drives": "heat"}]}
    )
    result = await _open_rooms(house)
    result = await _submit_room(house, result, room["id"], {"room_name": "Study", "room_sensor": STUDY})
    _form(result, "rooms")
    assert house.ca_entry.data["rooms"] == [{"id": room["id"], "name": "Study", "sensor": STUDY, "drives": "heat"}]

    result = await _submit_room(
        house, result, room["id"], {"room_name": "Study", "room_sensor": STUDY, "delete_room": True}
    )
    _form(result, "rooms")
    assert house.ca_entry.data["rooms"] == []
    assert _choices(result) == ["add_new", "zone_settings"]  # #1587: Room settings is always last

    # The zone reads the rooms (R3a PR 3): the save raises the "reload needed" repair and leaves the running zone as it
    # was (no reload by itself; the room outputs appear with the reload).
    assert house.ca_entry.state is ConfigEntryState.LOADED
    assert house.ca_entry.runtime_data is coordinator
    assert "rooms" not in coordinator.config
    assert _reload_issue(house) is not None


async def test_every_room_error_is_shown_and_the_bedroom_sensor_is_allowed(make_house) -> None:
    house = await _house(make_house)
    options = house.hass.config_entries.options
    companion = _companion(house)
    result = await _open_rooms(house)
    result = await _submit_room(house, result, "add_new", {"room_name": "Office", "room_sensor": OFFICE})
    _form(result, "rooms")

    result = await options.async_configure(result["flow_id"], {"room_manage": "add_new"})
    _form(result, "rooms_add")
    picker = next(k for k in result["data_schema"].schema if str(k) == "room_sensor")
    assert "device_class" not in result["data_schema"].schema[picker].config, "the server rules decide, not the picker"
    with pytest.raises(InvalidData):  # no sensor: Home Assistant's own schema refuses it
        await options.async_configure(result["flow_id"], {"room_name": "Den"})
    with pytest.raises(InvalidData):  # the picker offers sensors only
        await options.async_configure(
            result["flow_id"], {"room_name": "Den", "room_sensor": "climate.house_thermostat"}
        )

    for room, errors in (
        ({"room_name": "   ", "room_sensor": STUDY}, {"room_name": "room_name_required"}),
        ({"room_name": "x" * 41, "room_sensor": STUDY}, {"room_name": "room_name_invalid"}),
        ({"room_name": "oFFICE", "room_sensor": STUDY}, {"room_name": "room_name_duplicate"}),
        ({"room_name": "Den", "room_sensor": "sensor.does_not_exist"}, {"room_sensor": "room_sensor_not_found"}),
        ({"room_name": "Den", "room_sensor": HUMIDITY}, {"room_sensor": "room_sensor_not_temperature"}),
        ({"room_name": "Den", "room_sensor": MAIN}, {"room_sensor": "room_sensor_is_main"}),
        ({"room_name": "Den", "room_sensor": OUTDOOR}, {"room_sensor": "room_sensor_is_outdoor"}),
        ({"room_name": "Off\u200bice", "room_sensor": STUDY}, {"room_name": "room_name_invalid"}),
        ({"room_name": "Den", "room_sensor": companion}, {"room_sensor": "room_sensor_is_companion"}),
        ({"room_name": "Den", "room_sensor": OFFICE}, {"room_sensor": "room_sensor_duplicate"}),
    ):
        result = await options.async_configure(result["flow_id"], room)
        _form(result, "rooms_add")
        assert result["errors"] == errors, room
        assert result["description_placeholders"] == {"max": "10", "max_len": "40"}
    assert [r["name"] for r in house.ca_entry.data["rooms"]] == ["Office"], "a refused room is never saved"

    result = await options.async_configure(result["flow_id"], {"room_name": "Bedroom", "room_sensor": BEDROOM})
    _form(result, "rooms")
    # A numeric °F reading with no device class, picked through the flow's own picker.
    result = await _submit_room(house, result, "add_new", {"room_name": "Den", "room_sensor": NO_CLASS})
    _form(result, "rooms")
    assert [(r["name"], r["sensor"]) for r in house.ca_entry.data["rooms"]] == [
        ("Office", OFFICE),
        ("Bedroom", BEDROOM),
        ("Den", NO_CLASS),
    ]
    assert _reload_issue(house) is not None


async def test_the_eleventh_room_is_refused(make_house) -> None:
    house = await _house(make_house)
    hass, options = house.hass, house.hass.config_entries.options
    result = await _open_rooms(house)
    for i in range(MAX_ROOMS):
        sensor = f"sensor.room_{i}_temperature"
        hass.states.async_set(sensor, "70.0", _TEMP)
        result = await _submit_room(house, result, "add_new", {"room_name": f"Room {i}", "room_sensor": sensor})
        _form(result, "rooms")
    assert len(house.ca_entry.data["rooms"]) == MAX_ROOMS
    assert "add_new" not in _choices(result)
    assert not result["errors"], "the cap is a notice in the description, not a red error"
    placeholders = result["description_placeholders"]
    assert placeholders["count"] == "10" and placeholders["max"] == "10"
    assert placeholders["notice"].strip() == "This zone has the most rooms allowed (10). Delete a room to add another."
    with pytest.raises(InvalidData):
        await options.async_configure(result["flow_id"], {"room_manage": "add_new"})
    assert len(house.ca_entry.data["rooms"]) == MAX_ROOMS


async def test_a_zone_with_rooms_from_a_later_release_loads(make_house) -> None:
    rooms = [{"id": "a" * 32, "name": "Office", "sensor": OFFICE, "drives": "both", "priority": 2}]
    house = await _house(make_house, rooms=rooms)
    assert house.ca_entry.state is ConfigEntryState.LOADED
    result = await _open_rooms(house)
    assert _choices(result) == ["a" * 32, "add_new", "zone_settings"]
    assert house.ca_entry.data["rooms"] == rooms


async def test_a_registered_sensor_that_is_offline_now_can_be_added(make_house) -> None:
    """A temperature sensor that exists in the entity registry but has no state yet (offline) is accepted."""
    house = await _house(make_house)
    ent_reg = er.async_get(house.hass)
    offline = ent_reg.async_get_or_create(
        "sensor", "test", "attic-temp", suggested_object_id="attic_temperature", original_device_class="temperature"
    )
    assert house.hass.states.get(offline.entity_id) is None
    result = await _open_rooms(house)
    # A registry id (Home Assistant's selectors accept one) is not an entity id: not found.
    result = await _submit_room(house, result, "add_new", {"room_name": "Attic", "room_sensor": offline.id})
    _form(result, "rooms_add")
    assert result["errors"] == {"room_sensor": "room_sensor_not_found"}
    result = await house.hass.config_entries.options.async_configure(
        result["flow_id"], {"room_name": "Attic", "room_sensor": offline.entity_id}
    )
    _form(result, "rooms")
    assert house.ca_entry.data["rooms"][0]["sensor"] == offline.entity_id


async def test_editing_a_room_deleted_in_another_dialog_returns_to_the_list(make_house) -> None:
    """Two settings dialogs: one deletes the room the other is editing; the edit returns to the list, adds nothing."""
    house = await _house(make_house)
    options = house.hass.config_entries.options
    result = await _open_rooms(house)
    result = await _submit_room(house, result, "add_new", {"room_name": "Office", "room_sensor": OFFICE})
    room_id = house.ca_entry.data["rooms"][0]["id"]

    editing = await _open_rooms(house)
    editing = await options.async_configure(editing["flow_id"], {"room_manage": room_id})
    _form(editing, "rooms_edit")
    other = await _open_rooms(house)
    other = await _submit_room(
        house, other, room_id, {"room_name": "Office", "room_sensor": OFFICE, "delete_room": True}
    )
    assert house.ca_entry.data["rooms"] == []

    editing = await options.async_configure(editing["flow_id"], {"room_name": "Study", "room_sensor": STUDY})
    _form(editing, "rooms")
    assert house.ca_entry.data["rooms"] == [], "the edit did not turn into an add"
