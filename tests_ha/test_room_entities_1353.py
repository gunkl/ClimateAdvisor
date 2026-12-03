"""Issue #1353 (R3a PR 3): each room of a zone gets a "comfort demand" sensor and a "comfort delta" sensor.

Occupant story: the owner lists "Office" and "Bedroom" in Configure -> Rooms. After the reload that saving asks for,
each room shows "heat needed", "cool needed" or "satisfied" against the comfort band the zone holds right now (the
same edges as the Heat / Cool Threshold sensors), and a second, disabled-by-default sensor with how many degrees
outside the band the room is. They read the room's own sensor, not the thermostat's. A room right at the edge does not
flicker: it needs half a degree past the edge to change, half a degree back to release, and holds each state at least
ten minutes. A sensor that goes silent or unavailable makes the room's outputs unavailable, and a short dropout (15
minutes or less) does not make a room forget its state. Observe-only keeps publishing. Deleting a room removes its two
entities at once. A zone whose room later turns out to share a sensor with the main indoor sensor keeps running.

Real Home Assistant: the entity and device registries, the translation loader, the options flow, the issue registry,
the state machine and the frozen clock (``house.advance``); the real coordinator and sensor platform.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation

from custom_components.climate_advisor.const import DOMAIN
from tests_ha.house.builder import CA_DOMAIN

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
OFFICE = "sensor.office_temperature"
BEDROOM = "sensor.bedroom_temperature"
OFFICE_ID = "a" * 32
BEDROOM_ID = "b" * 32
ROOMS = [
    {"id": OFFICE_ID, "name": "Office", "sensor": OFFICE},
    {"id": BEDROOM_ID, "name": "Bedroom", "sensor": BEDROOM},
]
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}
_TEMP_C = {"unit_of_measurement": "°C", "device_class": "temperature"}


async def _house(make_house, *, rooms=ROOMS, units="us", **kwargs):
    house = await make_house(
        units=units,
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={MAIN: "72.0", OFFICE: "72.0", BEDROOM: "72.0"},
        ca_config={"indoor_temp_source": "sensor", "indoor_temp_entity": MAIN, "rooms": rooms, **kwargs},
    )
    attrs = _TEMP_C if units == "metric" else _TEMP_F
    for entity_id in (MAIN, OFFICE, BEDROOM):
        house.hass.states.async_set(entity_id, house.hass.states.get(entity_id).state, attrs)
    await house.advance(minutes=1)
    return house


def _entity_id(house, room_id: str, kind: str) -> str | None:
    unique_id = f"{house.ca_entry.entry_id}_room_{room_id}_{kind}"
    return er.async_get(house.hass).async_get_entity_id("sensor", CA_DOMAIN, unique_id)


def _demand(house, room_id: str = OFFICE_ID):
    entity_id = _entity_id(house, room_id, "demand")
    assert entity_id is not None
    state = house.hass.states.get(entity_id)
    assert state is not None
    return state


def _band(house) -> tuple[float, float]:
    """The band in force, read from the zone's own Heat / Cool Threshold sensors (in the install's unit)."""
    return float(house.sensor("heat_threshold").state), float(house.sensor("cool_threshold").state)


async def _set_room(house, sensor: str, value, attrs=None) -> None:
    attrs = attrs or (_TEMP_C if house.units == "metric" else _TEMP_F)
    house.hass.states.async_set(sensor, str(value), attrs)
    await house._drain()


async def test_two_entities_per_room_with_translated_names_states_and_the_zone_device(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    registry = er.async_get(hass)

    demand_id = _entity_id(house, OFFICE_ID, "demand")
    delta_id = _entity_id(house, OFFICE_ID, "delta")
    assert demand_id == "sensor.house_office_comfort_demand"
    assert delta_id == "sensor.house_office_comfort_delta"
    assert _entity_id(house, BEDROOM_ID, "demand") == "sensor.house_bedroom_comfort_demand"

    state = hass.states.get(demand_id)
    assert state.state == "satisfied"
    assert state.attributes["friendly_name"] == "House Office comfort demand"
    assert state.attributes["device_class"] == SensorDeviceClass.ENUM
    assert state.attributes["options"] == ["heat_needed", "cool_needed", "satisfied"]

    # Both belong to the zone's one device, and the translation key carries the room name placeholder.
    (zone_device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert (DOMAIN, entry.entry_id) in zone_device.identifiers
    for entity_id in (demand_id, delta_id):
        reg = registry.async_get(entity_id)
        assert reg.device_id == zone_device.id
        assert reg.config_entry_id == entry.entry_id
    assert registry.async_get(demand_id).translation_key == "room_comfort_demand"
    assert registry.async_get(delta_id).translation_key == "room_comfort_delta"

    # The delta sensor is disabled by default: registered, no state.
    assert registry.async_get(delta_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(delta_id) is None

    # Renaming the room changes the name, never the unique id (history stays).
    house.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "rooms": [{**ROOMS[0], "name": "Study"}, ROOMS[1]]}
    )
    await house.reload_zone()
    assert _entity_id(house, OFFICE_ID, "demand") == demand_id, "the entity id is built once and kept"
    assert hass.states.get(demand_id).attributes["friendly_name"] == "House Study comfort demand"


async def test_names_and_states_are_translated_in_every_language(make_house) -> None:
    """The real shipped catalogs: names carry the room placeholder, the three states are translated."""
    house = await _house(make_house)
    catalogs = Path(__file__).parent.parent / "custom_components" / DOMAIN / "translations"
    languages = sorted(p.stem for p in catalogs.glob("*.json"))
    assert len(languages) == 17
    english = await translation.async_get_translations(house.hass, "en", "entity", [DOMAIN])
    base = f"component.{DOMAIN}.entity.sensor"
    assert english[f"{base}.room_comfort_demand.name"] == "{room} comfort demand"
    assert english[f"{base}.room_comfort_demand.state.heat_needed"] == "Heat needed"
    seen_names = set()
    for lang in languages:
        found = await translation.async_get_translations(house.hass, lang, "entity", [DOMAIN])
        for key in ("name", "state.heat_needed", "state.cool_needed", "state.satisfied"):
            assert found[f"{base}.room_comfort_demand.{key}"], (lang, key)
        assert "{room}" in found[f"{base}.room_comfort_demand.name"], lang
        assert "{room}" in found[f"{base}.room_comfort_delta.name"], lang
        seen_names.add(found[f"{base}.room_comfort_demand.name"])
        if lang != "en":
            assert found[f"{base}.room_comfort_demand.state.heat_needed"] != "Heat needed", lang
    assert len(seen_names) == 17, "every language has its own wording"


async def test_a_german_install_names_the_entity_in_german(make_house) -> None:
    house = await _house(make_house)
    house.hass.config.language = "de"
    await house.reload_zone()
    state = _demand(house)
    assert state.attributes["friendly_name"] == "House Office Komfortbedarf"
    # The state itself stays the language-independent value an automation compares against.
    assert state.state == "satisfied"


async def test_demand_follows_the_room_sensor_against_the_band_with_hysteresis_and_dwell(make_house) -> None:
    house = await _house(make_house)
    low, high = _band(house)
    mid = (low + high) / 2
    assert _demand(house).state == "satisfied"
    await house.advance(minutes=11)  # past the first state's minimum hold

    # More than half a degree below the low edge: heat needed (at once; the first state's hold is over).
    await _set_room(house, OFFICE, low - 1.0)
    state = _demand(house)
    assert state.state == "heat_needed"
    assert state.attributes["delta"] == pytest.approx(-1.0, abs=0.05)
    assert state.attributes["target_low"] == pytest.approx(low, abs=0.05)
    assert state.attributes["target_high"] == pytest.approx(high, abs=0.05)
    assert state.attributes["temperature"] == pytest.approx(low - 1.0, abs=0.05)
    assert state.attributes["source_entity"] == OFFICE
    assert state.attributes["offset_from_main"] == pytest.approx(low - 1.0 - 72.0, abs=0.05)
    assert state.attributes["band_context"] in ("comfort", "sleep", "prefer_savings", "away", "vacation")
    assert state.attributes["automation_enabled"] is True
    assert "zone_hvac_action" in state.attributes

    # Back inside the band, but not yet half a degree inside: still heat needed (hysteresis).
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low + 0.2)
    assert _demand(house).state == "heat_needed"
    assert _demand(house).attributes["delta"] == 0.0, "the delta is the distance outside the band: 0 inside"

    # Half a degree inside releases it ...
    await _set_room(house, OFFICE, low + 0.6)
    assert _demand(house).state == "satisfied"

    # ... but a new state is held ten minutes: a dip right after the release changes nothing until the hold ends.
    await _set_room(house, OFFICE, low - 1.0)
    assert _demand(house).state == "satisfied", "inside the 10-minute hold"
    await house.advance(minutes=9)
    assert _demand(house).state == "satisfied"
    await house.advance(minutes=2)  # the hold ended: the room is re-decided at once, no sensor event needed
    assert _demand(house).state == "heat_needed"

    # The far side: crossing the whole band flips directly (after the hold).
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, high + 1.0)
    assert _demand(house).state == "cool_needed"
    assert _demand(house).attributes["delta"] == pytest.approx(1.0, abs=0.05)
    assert _demand(house, BEDROOM_ID).state == "satisfied", "each room has its own sensor and its own latch"
    assert mid  # (the other room stayed in the middle of the band all along)


async def test_a_room_at_the_edge_does_not_chatter_in_the_entry_or_the_release_zone(make_house) -> None:
    house = await _house(make_house)
    low, _high = _band(house)
    await house.advance(minutes=11)
    changes: list[str] = []
    entity_id = _entity_id(house, OFFICE_ID, "demand")

    def _record(event) -> None:
        new = event.data["new_state"]
        if new is not None and (event.data["old_state"] is None or new.state != event.data["old_state"].state):
            changes.append(new.state)

    house.hass.bus.async_listen("state_changed", lambda e: _record(e) if e.data["entity_id"] == entity_id else None)

    # Entry side: noise of +-0.35 degrees around the low edge for three hours, a reading every 3 minutes. Inside the
    # 0.5 margin the room is never "heat needed".
    wobble = (-0.3, 0.3, -0.2, 0.25, -0.35, 0.2)
    for i in range(60):
        await _set_room(house, OFFICE, low + wobble[i % len(wobble)])
        await house.advance(minutes=3)
    assert changes == [], "inside the +-0.5 margin the state never moves"

    # Genuinely cold (>0.5 below the edge): one change to heat needed, then it stays through the noise.
    for i in range(30):
        await _set_room(house, OFFICE, low - 1.0 + wobble[i % len(wobble)] / 2)
        await house.advance(minutes=3)
    assert changes == ["heat_needed"]

    # Release side: now latched, the room warms into the release zone (back inside the band, but not 0.5 inside). Noise
    # between the edge and 0.45 inside it, for three hours, must not release the room.
    zone = (0.1, 0.45, 0.2, 0.4, 0.15, 0.35)
    for i in range(60):
        await _set_room(house, OFFICE, low + zone[i % len(zone)])
        await house.advance(minutes=3)
    assert changes == ["heat_needed"], "in the release zone a latched room is not released, however long it stays"
    assert _demand(house).attributes["delta"] == 0.0, "inside the band (so delta 0) and still heat needed"

    # Only a clear 0.5 back inside releases it, once.
    await _set_room(house, OFFICE, low + 0.7)
    assert changes == ["heat_needed", "satisfied"]


async def test_unavailable_stale_and_non_numeric_sensors_make_the_room_unavailable_and_it_recovers(make_house) -> None:
    house = await _house(make_house)
    entity_id = _entity_id(house, OFFICE_ID, "demand")
    assert _demand(house).state == "satisfied"

    await _set_room(house, OFFICE, "unavailable")
    assert house.hass.states.get(entity_id).state == STATE_UNAVAILABLE
    assert _demand(house, BEDROOM_ID).state == "satisfied", "the other room is untouched"

    await _set_room(house, OFFICE, 72.0)
    assert _demand(house).state == "satisfied", "back at once (the latch restarted: no hold)"

    await _set_room(house, OFFICE, "not a number")
    assert house.hass.states.get(entity_id).state == STATE_UNAVAILABLE
    await _set_room(house, OFFICE, 72.0)

    # Silent for more than 120 minutes while it keeps its value: unavailable at the next cycle, back on a report.
    await house.advance(minutes=121)
    await house.coordinator.async_refresh()
    await house._drain()
    assert house.hass.states.get(entity_id).state == STATE_UNAVAILABLE, "stale: not reported for over two hours"
    house.hass.states.async_set(OFFICE, "72.0", _TEMP_F)  # a report; an unchanged value still counts
    await house._drain()
    assert _demand(house).state == "satisfied"

    # A thermostat-wide update failure makes the room's outputs unavailable like every other zone sensor.
    original = house.coordinator._async_update_data_impl

    async def _fail():
        raise RuntimeError("simulated update failure")

    house.coordinator._async_update_data_impl = _fail
    try:
        await house.coordinator.async_refresh()
        await house._drain()
        assert house.hass.states.get(entity_id).state == STATE_UNAVAILABLE
    finally:
        house.coordinator._async_update_data_impl = original
    await house.coordinator.async_refresh()
    await house._drain()
    assert _demand(house).state == "satisfied"


async def test_delta_sensor_enabled_shows_the_signed_distance_as_a_temperature_delta(make_house) -> None:
    house = await _house(make_house)
    registry = er.async_get(house.hass)
    delta_id = _entity_id(house, OFFICE_ID, "delta")
    registry.async_update_entity(delta_id, disabled_by=None)
    await house.reload_zone()
    low, high = _band(house)

    state = house.hass.states.get(delta_id)
    assert state.state == "0.0"
    assert state.attributes["unit_of_measurement"] == "°F"
    assert state.attributes["device_class"] == "temperature_delta", "scale-only conversion for a difference"
    assert state.attributes["state_class"] == "measurement"
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low - 2.3)
    assert float(house.hass.states.get(delta_id).state) == pytest.approx(-2.3, abs=0.05)
    await _set_room(house, OFFICE, high + 1.7)
    assert float(house.hass.states.get(delta_id).state) == pytest.approx(1.7, abs=0.05)
    await _set_room(house, OFFICE, "unavailable")
    assert house.hass.states.get(delta_id).state == STATE_UNAVAILABLE


async def test_a_celsius_install_shows_the_delta_in_celsius_not_fahrenheit(make_house) -> None:
    house = await _house(make_house, units="metric")
    registry = er.async_get(house.hass)
    delta_id = _entity_id(house, OFFICE_ID, "delta")
    registry.async_update_entity(delta_id, disabled_by=None)
    await house.reload_zone()
    low, high = _band(house)  # degrees C
    await house.advance(minutes=11)

    await _set_room(house, OFFICE, round(low - 2.0, 2))  # 2.0 C below the edge
    state = house.hass.states.get(delta_id)
    assert state.attributes["unit_of_measurement"] == "°C"
    assert float(state.state) == pytest.approx(-2.0, abs=0.06), "scale only: 2 C is 3.6 F, never 3.6 - 32"
    demand = _demand(house)
    assert demand.state == "heat_needed"
    assert demand.attributes["delta"] == pytest.approx(-2.0, abs=0.06)
    assert demand.attributes["temperature"] == pytest.approx(low - 2.0, abs=0.06)
    assert demand.attributes["target_low"] == pytest.approx(low, abs=0.06)

    # 0.3 C past the edge (about 0.54 F) is enough; 0.2 C (0.36 F) is not.
    await _set_room(house, OFFICE, round(low + 0.4, 2))
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, round(high + 0.2, 2))
    assert _demand(house).state == "satisfied"
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, round(high + 0.4, 2))
    assert _demand(house).state == "cool_needed"


async def test_changing_the_delta_sensors_unit_scales_and_never_adds_the_offset(make_house) -> None:
    """The reason for temperature_delta: a unit change in the entity settings converts by scale (2 F is 1.1 C)."""
    house = await _house(make_house)
    registry = er.async_get(house.hass)
    delta_id = _entity_id(house, OFFICE_ID, "delta")
    registry.async_update_entity(delta_id, disabled_by=None)
    await house.reload_zone()
    low, _high = _band(house)
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low - 2.0)
    assert float(house.hass.states.get(delta_id).state) == pytest.approx(-2.0, abs=0.05)

    registry.async_update_entity_options(delta_id, "sensor", {"unit_of_measurement": "°C"})
    await house.reload_zone()
    state = house.hass.states.get(delta_id)
    assert state.attributes["unit_of_measurement"] == "°C"
    assert float(state.state) == pytest.approx(-2.0 / 1.8, abs=0.06), (
        "a temperature class would say about -16.7 (-2 F - 32)"
    )


async def test_observe_only_keeps_publishing_and_says_so(make_house) -> None:
    house = await _house(make_house)
    low, _high = _band(house)
    await house.advance(minutes=11)
    assert _demand(house).attributes["automation_enabled"] is True

    await house.set_automation(False)
    await house.coordinator.async_refresh()
    await house._drain()
    state = _demand(house)
    assert state.attributes["automation_enabled"] is False
    await _set_room(house, OFFICE, low - 1.0)
    state = _demand(house)
    assert state.state == "heat_needed", "observe-only still publishes the demand"
    assert state.attributes["automation_enabled"] is False

    await house.set_automation(True)
    await house.coordinator.async_refresh()
    await house._drain()
    assert _demand(house).attributes["automation_enabled"] is True


async def test_deleting_a_room_through_the_options_flow_removes_its_entities_and_asks_for_a_reload(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    registry = er.async_get(hass)
    delta_id = _entity_id(house, OFFICE_ID, "delta")
    assert delta_id is not None, "the disabled delta sensor is registered too"

    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "rooms"})
    result = await options.async_configure(result["flow_id"], {"room_manage": OFFICE_ID})
    assert result["step_id"] == "rooms_edit"
    result = await options.async_configure(
        result["flow_id"], {"room_name": "Office", "room_sensor": OFFICE, "delete_room": True}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "rooms"
    assert [r["id"] for r in entry.data["rooms"]] == [BEDROOM_ID]

    # Gone from the registry at once (both kinds, including the disabled one); the other room is untouched.
    assert _entity_id(house, OFFICE_ID, "demand") is None
    assert _entity_id(house, OFFICE_ID, "delta") is None
    assert registry.async_get("sensor.house_office_comfort_demand") is None
    assert hass.states.get("sensor.house_office_comfort_demand") is None
    assert _entity_id(house, BEDROOM_ID, "demand") is not None
    # Saving a room now raises the "reload needed" repair (the outputs come and go with a reload).
    assert ir.async_get(hass).async_get_issue(CA_DOMAIN, f"reload_needed_{entry.entry_id}") is not None

    await house.reload_zone()
    left = sorted(
        e.unique_id.removeprefix(f"{entry.entry_id}_room_")
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if "_room_" in e.unique_id
    )
    assert left == sorted([f"{BEDROOM_ID}_demand", f"{BEDROOM_ID}_delta"])


async def test_adding_a_room_through_the_options_flow_creates_its_entities_after_the_reload(make_house) -> None:
    house = await _house(make_house, rooms=[])
    hass, entry = house.hass, house.ca_entry
    assert _entity_id(house, OFFICE_ID, "demand") is None

    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "rooms"})
    result = await options.async_configure(result["flow_id"], {"room_manage": "add_new"})
    result = await options.async_configure(result["flow_id"], {"room_name": "Den", "room_sensor": OFFICE})
    assert result["step_id"] == "rooms"
    (room,) = entry.data["rooms"]
    assert ir.async_get(hass).async_get_issue(CA_DOMAIN, f"reload_needed_{entry.entry_id}") is not None
    assert _entity_id(house, room["id"], "demand") is None, "the running zone has not been reloaded yet"

    await house.reload_zone()
    state = _demand(house, room["id"])
    assert state.state == "satisfied"
    assert state.attributes["friendly_name"] == "House Den comfort demand"


@pytest.mark.parametrize(
    ("heating_system", "expected"),
    [
        ("forced_air", "forced_air"),
        ("radiators", "radiators"),
        ("underfloor", "underfloor"),
        (..., "forced_air"),  # an entry from before the option stores nothing
    ],
)
async def test_the_demand_sensor_says_which_heating_system_the_zone_has(make_house, heating_system, expected) -> None:
    """Issue #1775: the zone's own setting rides on the demand sensor (never detected) so one automation can branch."""
    house = await _house(make_house, heating_system=heating_system)
    assert _demand(house).attributes["heating_system"] == expected
    assert _demand(house, BEDROOM_ID).attributes["heating_system"] == expected


async def test_changing_the_heating_system_and_reloading_updates_the_attribute_without_a_new_entity(make_house) -> None:
    house = await _house(make_house, heating_system="radiators")
    hass, entry = house.hass, house.ca_entry
    entity_id = _entity_id(house, OFFICE_ID, "demand")
    assert _demand(house).attributes["heating_system"] == "radiators"

    hass.config_entries.async_update_entry(entry, data={**entry.data, "heating_system": "underfloor"})
    await house.reload_zone()

    assert _entity_id(house, OFFICE_ID, "demand") == entity_id, "same entity, same unique id"
    assert _demand(house).attributes["heating_system"] == "underfloor"
    assert _demand(house).state == "satisfied", "only an attribute changed"


async def test_a_room_whose_sensor_later_became_the_main_sensor_keeps_working_and_logs_once(make_house, caplog) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.climate_advisor.room_tracker")
    rooms = [{"id": OFFICE_ID, "name": "Office", "sensor": MAIN}]  # the main indoor sensor is also a room's sensor
    house = await _house(make_house, rooms=rooms)
    low, _high = _band(house)
    assert house.ca_entry.state.value == "loaded"
    assert _demand(house).state == "satisfied"
    overlap = [r for r in caplog.records if "also feeds the zone" in r.getMessage()]
    assert len(overlap) == 1 and "main indoor sensor" in overlap[0].getMessage()
    assert "Office" not in overlap[0].getMessage(), "the room's name is not logged, only its id"

    await house.advance(minutes=11)
    await _set_room(house, MAIN, low - 1.0)
    assert _demand(house).state == "heat_needed"
    assert _demand(house).attributes["offset_from_main"] == pytest.approx(0.0, abs=0.01)


async def test_a_room_with_a_missing_or_text_sensor_shows_unavailable_and_does_not_break_the_zone(make_house) -> None:
    rooms = [
        {"id": OFFICE_ID, "name": "Office", "sensor": "sensor.gone_temperature"},
        {"id": BEDROOM_ID, "name": "Bedroom", "sensor": "sensor.firmware_text"},
    ]
    house = await make_house(
        units="us",
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={"sensor.firmware_text": "v1.2.3"},
        ca_config={"rooms": rooms},
    )
    await house.advance(minutes=1)
    assert house.ca_entry.state.value == "loaded"
    assert _demand(house).state == STATE_UNAVAILABLE
    assert _demand(house, BEDROOM_ID).state == STATE_UNAVAILABLE
    await house.coordinator.async_refresh()
    await house._drain()
    assert house.sensor("automation_status").state != STATE_UNAVAILABLE


async def test_room_readings_are_recorded_in_the_chart_log(make_house) -> None:
    house = await _house(make_house)
    await _set_room(house, OFFICE, 70.5)
    await _set_room(house, BEDROOM, "unavailable")
    await house.advance(minutes=31)
    row = house.coordinator._chart_log.last_entry()
    assert row["room_temps"] == {OFFICE_ID: 70.5, BEDROOM_ID: None}
    # Never mixed into the thermal model's sensor map.
    assert OFFICE not in row["indoor_sensors"]


async def test_a_zone_with_no_rooms_writes_no_room_key_to_the_chart_log(make_house) -> None:
    house = await _house(make_house, rooms=[])
    await house.advance(minutes=31)
    assert "room_temps" not in house.coordinator._chart_log.last_entry()


async def test_the_catalog_files_are_the_ones_the_code_names() -> None:
    """strings.json is the English source of every catalog the entities use."""
    package = Path(__file__).parent.parent / "custom_components" / DOMAIN
    strings = json.loads((package / "strings.json").read_text(encoding="utf-8"))
    sensor = strings["entity"]["sensor"]
    assert set(sensor["room_comfort_demand"]["state"]) == {"heat_needed", "cool_needed", "satisfied"}
    assert "{room}" in sensor["room_comfort_delta"]["name"]


async def test_a_five_minute_blip_in_the_release_zone_keeps_the_state(make_house) -> None:
    """A room latched heat_needed that is in the release zone (0.3 F inside the edge) comes back heat_needed."""
    house = await _house(make_house)
    low, _high = _band(house)
    entity_id = _entity_id(house, OFFICE_ID, "demand")
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low - 1.0)
    assert _demand(house).state == "heat_needed"
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low + 0.3)  # release zone: inside the band, not 0.5 inside
    assert _demand(house).state == "heat_needed"

    seen: list[str] = []
    house.hass.bus.async_listen(
        "state_changed",
        lambda e: (
            seen.append(e.data["new_state"].state)
            if e.data["entity_id"] == entity_id and e.data["old_state"].state != e.data["new_state"].state
            else None
        ),
    )
    await _set_room(house, OFFICE, "unavailable")
    assert house.hass.states.get(entity_id).state == STATE_UNAVAILABLE, "the dropout itself is still shown"
    await house.advance(minutes=5)
    await _set_room(house, OFFICE, low + 0.3)
    assert seen == [STATE_UNAVAILABLE, "heat_needed"], "a fresh start would have said satisfied"


async def test_a_twenty_minute_outage_resets_the_room(make_house) -> None:
    house = await _house(make_house)
    low, _high = _band(house)
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low - 1.0)
    await house.advance(minutes=11)
    await _set_room(house, OFFICE, low + 0.3)
    assert _demand(house).state == "heat_needed"

    await _set_room(house, OFFICE, "unavailable")
    await house.advance(minutes=20)
    await house.coordinator.async_refresh()  # a cycle during the outage: still unavailable, the grace is over
    await house._drain()
    assert _demand(house).state == STATE_UNAVAILABLE
    await _set_room(house, OFFICE, low + 0.3)
    assert _demand(house).state == "satisfied", "after more than 15 minutes the room starts fresh: no latch"


async def test_a_steady_room_with_one_blip_is_unavailable_once_then_the_same_state(make_house) -> None:
    house = await _house(make_house)
    entity_id = _entity_id(house, OFFICE_ID, "demand")
    await house.advance(minutes=11)
    seen: list[str] = []
    house.hass.bus.async_listen(
        "state_changed",
        lambda e: (
            seen.append(e.data["new_state"].state)
            if e.data["entity_id"] == entity_id and e.data["old_state"].state != e.data["new_state"].state
            else None
        ),
    )
    await _set_room(house, OFFICE, "unavailable")
    await _set_room(house, OFFICE, 72.0)
    assert seen == [STATE_UNAVAILABLE, "satisfied"]


async def test_a_silent_sensor_goes_unavailable_at_two_hours_not_at_the_next_cycle(make_house) -> None:
    house = await _house(make_house)
    entity_id = _entity_id(house, OFFICE_ID, "demand")
    house.hass.states.async_set(OFFICE, "72.0", _TEMP_F)  # a report now
    await house._drain()
    await house.advance(minutes=119)
    assert house.hass.states.get(entity_id).state == "satisfied"
    await house.advance(minutes=2)  # 121 minutes after the report: the one-shot timer fired, no cycle needed
    assert house.hass.states.get(entity_id).state == STATE_UNAVAILABLE


async def test_the_zone_hvac_action_on_a_room_follows_the_thermostat_at_once(make_house) -> None:
    house = await _house(make_house)
    climate_id = house.ca_entry.data["climate_entity"]
    state = house.hass.states.get(climate_id)
    before = _demand(house).attributes["zone_hvac_action"]
    new_action = "cooling" if before != "cooling" else "heating"
    house.hass.states.async_set(climate_id, state.state, {**state.attributes, "hvac_action": new_action})
    await house._drain()
    assert _demand(house).attributes["zone_hvac_action"] == new_action


async def test_a_refresh_that_changes_nothing_writes_no_state(make_house) -> None:
    house = await _house(make_house)
    entity = house.hass.data["entity_components"]["sensor"].get_entity(_entity_id(house, OFFICE_ID, "demand"))
    writes: list[int] = []
    original = entity.async_write_ha_state
    entity.async_write_ha_state = lambda: (writes.append(1), original())[1]
    for _ in range(3):
        await house.coordinator.async_refresh()
        await house._drain()
    assert writes == [], "three coordinator updates, nothing changed: not one state write"
    await _set_room(house, OFFICE, 72.4)
    assert writes == [1], "a changed temperature is written once"


async def test_a_room_entity_left_behind_by_a_deleted_room_is_removed_when_the_zone_loads(make_house) -> None:
    house = await _house(make_house)
    registry = er.async_get(house.hass)
    ghost = registry.async_get_or_create(
        "sensor", CA_DOMAIN, f"{house.ca_entry.entry_id}_room_{'c' * 32}_demand", config_entry=house.ca_entry
    )
    other_zone = registry.async_get_or_create("sensor", CA_DOMAIN, "someone_elses_room_x_demand")
    assert registry.async_get(ghost.entity_id) is not None
    await house.reload_zone()
    assert registry.async_get(ghost.entity_id) is None, "no room has that id any more"
    assert registry.async_get(other_zone.entity_id) is not None, "only this zone's own entries are touched"
    assert _entity_id(house, OFFICE_ID, "demand") is not None
