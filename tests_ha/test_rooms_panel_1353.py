"""Issue #1353 (R3a PR 5): the Rooms panel's endpoint, ``GET /api/climate_advisor/rooms``.

Occupant story: the owner lists "Office" and "Bedroom" in Configure -> Rooms. After a few days of heating the
dashboard's Rooms panel says the Office sits below its own target between furnace runs ("open the register
more") and the Bedroom sits above it ("close it a bit"), once there are at least 6 hours to judge by (since 1.0.56,
Issue #1930: the advice comes from the gap between runs; the offset while heating is still shown). It is advice
only: nothing here moves a register. A zone with no rooms answers an empty list.

Real Home Assistant: the real coordinator and chart log, the sensor platform's live room tracker, real HTTP
requests with and without a token.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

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


async def _house(make_house, *, rooms=ROOMS, heating_system=None):
    house = await make_house(
        units="us",
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={MAIN: "72.0", OFFICE: "72.0", BEDROOM: "72.0"},
        ca_config={"indoor_temp_source": "sensor", "indoor_temp_entity": MAIN, "rooms": rooms}
        | ({"heating_system": heating_system} if heating_system else {}),
    )
    for entity_id in (MAIN, OFFICE, BEDROOM):
        house.hass.states.async_set(entity_id, house.hass.states.get(entity_id).state, _TEMP_F)
    await house.advance(minutes=1)
    return house


def _seed_heating(house, hours: float, office_offset: float, bedroom_offset: float) -> None:
    """Half-hourly chart rows ending 30 minutes ago, heating and idle in turn, the main sensor at 70, the rooms offset
    from it, the comfort range 69-71 °F (so the Office at 68 is below its target between runs, the Bedroom at 72
    above)."""
    log = house.coordinator._chart_log
    now = dt_util.now()
    steps = int(hours * 2)
    for i in range(steps, 0, -1):
        log.append(
            hvac="heating" if i % 2 == 0 else "idle",
            lower=69.0,
            upper=71.0,
            fan=False,
            indoor=70.0,
            outdoor=30.0,
            ts=(now - timedelta(minutes=30 * i + 40)).isoformat(),
            indoor_sensors={MAIN: 70.0},
            room_temps={OFFICE_ID: 70.0 + office_offset, BEDROOM_ID: 70.0 + bedroom_offset},
        )


async def _client(house, hass_client, hass_admin_user):
    refresh = await house.hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/app")
    return await hass_client(house.hass.auth.async_create_access_token(refresh))


async def test_endpoint_reports_each_rooms_numbers_and_advice(make_house, hass_client, hass_admin_user) -> None:
    house = await _house(make_house)
    _seed_heating(house, hours=16, office_offset=-2.0, bedroom_offset=2.0)
    client = await _client(house, hass_client, hass_admin_user)

    resp = await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})
    assert resp.status == 200
    body = await resp.json()
    assert body["unit"] == "fahrenheit"
    assert (body["window_days"], body["min_hours"], body["limit"]) == (7, 6.0, 1.5)
    office, bedroom = body["rooms"]
    assert (office["name"], bedroom["name"]) == ("Office", "Bedroom")
    assert office["state"] == "satisfied" and office["temperature"] == 72.0  # the live room entity, in the band
    assert office["heating"]["advice"] == "open_more" and office["heating"]["offset"] == pytest.approx(-2.0, abs=0.2)
    assert bedroom["heating"]["advice"] == "close_a_bit" and bedroom["heating"]["offset"] == pytest.approx(2.0, abs=0.2)
    assert office["heating"]["hours"] >= 6
    assert office["between_runs"]["d7"]["gap"] == pytest.approx(-1.0, abs=0.1)
    assert bedroom["between_runs"]["d7"]["gap"] == pytest.approx(1.0, abs=0.1)
    assert office["heating"]["caution"] is None and bedroom["heating"]["caution"] is None
    assert office["cooling"] is None
    assert any(v is not None for v in office["trend"]) and len(office["trend"]) == 56


async def test_under_six_hours_is_learning_and_the_endpoint_is_read_only(
    make_house, hass_client, hass_admin_user
) -> None:
    house = await _house(make_house)
    _seed_heating(house, hours=3, office_offset=-4.0, bedroom_offset=0.0)
    client = await _client(house, hass_client, hass_admin_user)
    body = await (await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})).json()
    assert body["rooms"][0]["heating"]["advice"] == "learning"
    assert (await client.post("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})).status == 405


async def test_a_zone_with_no_rooms_answers_an_empty_list(make_house, hass_client, hass_admin_user) -> None:
    house = await _house(make_house, rooms=[])
    assert house.coordinator.room_tracker is None
    client = await _client(house, hass_client, hass_admin_user)
    resp = await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})
    assert resp.status == 200
    assert (await resp.json())["rooms"] == []


@pytest.mark.parametrize(
    ("heating_system", "expected"),
    [
        (None, "forced_air"),
        ("forced_air", "forced_air"),
        ("radiators", "radiators"),
        ("underfloor", "underfloor"),
        ("room_heater", "room_heater"),
    ],
)
async def test_the_payload_names_the_zones_heating_system(
    make_house, hass_client, hass_admin_user, heating_system, expected
) -> None:
    """A radiators / underfloor zone's panel shows valve wording for heating, forced air keeps the register wording:
    the panel reads ``heating_system`` from this payload (the zone's own setting, never auto-detected). The advice
    codes are the same in those zones; only the words differ (tests/rooms_panel_1353.mjs)."""
    house = await _house(make_house, heating_system=heating_system)
    _seed_heating(house, hours=16, office_offset=-2.0, bedroom_offset=2.0)
    client = await _client(house, hass_client, hass_admin_user)
    body = await (await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})).json()
    assert body["heating_system"] == expected
    # one heater without ducts has nothing to turn per room: its codes only explain the gap (Issue #2009)
    codes = ["cooler_is_normal", "warmer_is_normal"] if expected == "room_heater" else ["open_more", "close_a_bit"]
    assert [r["heating"]["advice"] for r in body["rooms"]] == codes


async def test_the_endpoint_needs_a_token(make_house, hass_client_no_auth) -> None:
    house = await _house(make_house)
    client = await hass_client_no_auth()
    resp = await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})
    assert resp.status == 401


async def test_the_live_tracker_is_released_when_the_zone_unloads(make_house) -> None:
    house = await _house(make_house)
    assert house.coordinator.room_tracker is not None
    coordinator = house.coordinator
    await house.hass.config_entries.async_unload(house.ca_entry.entry_id)
    await house.hass.async_block_till_done()
    assert coordinator.room_tracker is None
