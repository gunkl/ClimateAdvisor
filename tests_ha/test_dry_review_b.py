"""DRY review B against real Home Assistant.

* F2: the real ``/config`` view sends ``effective`` on the engine rows (what ``prediction_engines`` reads from the live
  entry), and the stored emitter choice of a forced-air zone reads as the default.
* F5: a Rooms panel offset and the room entity's ``offset_from_main`` use the same main reading even when the main
  sensor reports in a different unit than the zone (a misconfiguration the integration already warns about).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.climate_advisor.api import ClimateAdvisorConfigView
from tests_ha.house.builder import CA_DOMAIN

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
OFFICE = "sensor.office_temperature"
OFFICE_ID = "a" * 32
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}
_TEMP_C = {"unit_of_measurement": "°C", "device_class": "temperature"}


async def _settings(house) -> dict[str, dict]:
    query = {"entry_id": house.ca_entry.entry_id}
    request = SimpleNamespace(
        app={"hass": house.hass},
        query=query,
        rel_url=SimpleNamespace(query=query),
        method="GET",
        path="/api/climate_advisor/config",
        remote="t",
    )
    response = await ClimateAdvisorConfigView().get(request)
    return {s["key"]: s for s in json.loads(response.text)["settings"]}


async def _house(make_house, **ca_config):
    return await make_house(units="us", profile="scripted", initial_indoor_f=72.0, ca_config=ca_config)


async def test_the_config_view_sends_the_engines_in_force(make_house) -> None:
    house = await _house(make_house, heating_system="radiators", primary_engine="emitter", shadow_engine="v4")
    rows = await _settings(house)
    assert (rows["primary_engine"]["effective"], rows["shadow_engine"]["effective"]) == ("emitter", "v4")


async def test_a_stored_emitter_choice_on_forced_air_reads_as_the_default_in_the_payload(make_house) -> None:
    house = await _house(make_house, heating_system="forced_air", primary_engine="emitter", shadow_engine="v4")
    rows = await _settings(house)
    assert rows["primary_engine"]["value"] == "emitter", "the stored choice is kept"
    assert (rows["primary_engine"]["effective"], rows["shadow_engine"]["effective"]) == ("v4", "none")


async def test_a_comparison_equal_to_the_prediction_engine_reads_as_none_in_the_payload(make_house) -> None:
    house = await _house(make_house, primary_engine="v3", shadow_engine="v3")
    rows = await _settings(house)
    assert rows["shadow_engine"]["value"] == "v3"
    assert (rows["primary_engine"]["effective"], rows["shadow_engine"]["effective"]) == ("v3", "none")


async def test_the_room_offset_and_the_chart_log_main_reading_agree_when_the_sensor_unit_differs(make_house) -> None:
    rooms = [{"id": OFFICE_ID, "name": "Office", "sensor": OFFICE}]
    house = await make_house(
        units="us",
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={MAIN: "70.0", OFFICE: "72.0"},
        ca_config={"indoor_temp_source": "sensor", "indoor_temp_entity": MAIN, "rooms": rooms},
    )
    # The main sensor claims degrees C while the zone is Fahrenheit: the resolver reads the number in the zone's unit.
    house.hass.states.async_set(MAIN, "70.0", _TEMP_C)
    house.hass.states.async_set(OFFICE, "72.0", _TEMP_F)
    await house.advance(minutes=31)
    row = house.coordinator._chart_log.last_entry()
    main_f = row["indoor_sensors"][MAIN]
    assert main_f == pytest.approx(70.0)
    unique_id = f"{house.ca_entry.entry_id}_room_{OFFICE_ID}_demand"
    entity_id = er.async_get(house.hass).async_get_entity_id("sensor", CA_DOMAIN, unique_id)
    assert entity_id is not None
    state = house.hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["offset_from_main"] == pytest.approx(72.0 - main_f, abs=0.05)
