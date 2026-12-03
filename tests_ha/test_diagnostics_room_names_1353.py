"""Issue #1353: room names stay out of the diagnostics download.

Occupant story: a zone has rooms called "Emma's room" and "Office". The person downloads diagnostics (Settings ->
Devices & Services -> Climate Advisor -> Download diagnostics) and attaches the file to a public GitHub issue. No room
name may be in the file; the rooms are still told apart (``room_1``, ``room_2``) and keep their ids and sensors so a
maintainer can read the chart log rows, which are keyed by room id.

Real Home Assistant: the real coordinator and config entry, the real diagnostics hook and the real ``dump_diagnostics``
payload builder (``async_get_diagnostics_payload``).
"""

from __future__ import annotations

import json

import pytest

from custom_components.climate_advisor.diagnostics import async_get_config_entry_diagnostics

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
EMMA = "sensor.emma_temperature"
OFFICE = "sensor.office_temperature"
EMMA_ID = "a" * 32
OFFICE_ID = "b" * 32
ROOMS = [
    {"id": EMMA_ID, "name": "Emma's room", "sensor": EMMA},
    {"id": OFFICE_ID, "name": "Zoltan Office", "sensor": OFFICE},
]
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}


async def test_the_diagnostics_download_has_no_room_name(make_house) -> None:
    house = await make_house(
        units="us",
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={MAIN: "72.0", EMMA: "72.0", OFFICE: "72.0"},
        ca_config={"indoor_temp_source": "sensor", "indoor_temp_entity": MAIN, "rooms": ROOMS},
    )
    for entity_id in (MAIN, EMMA, OFFICE):
        house.hass.states.async_set(entity_id, "72.0", _TEMP_F)
    await house.advance(minutes=65)  # chart rows with room temperatures

    download = await async_get_config_entry_diagnostics(house.hass, house.ca_entry)
    text = json.dumps(download, default=str)

    assert "Emma" not in text
    assert "Zoltan" not in text
    assert [(r["id"], r["name"], r["sensor"]) for r in download["config"]["rooms"]] == [
        (EMMA_ID, "room_1", EMMA),
        (OFFICE_ID, "room_2", OFFICE),
    ]
    # The stored zone still has the real names.
    assert [r["name"] for r in house.ca_entry.data["rooms"]] == ["Emma's room", "Zoltan Office"]
