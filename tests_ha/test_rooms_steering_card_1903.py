"""Real-HA tests for Issue #1903: the Steering section of the dashboard's Rooms card.

Occupant story (brodybuster, #1353 / #1587): the downstairs rooms steer the heating. The person opens the Analysis tab
and the Rooms card says steering is on, the heating group is steering, Living and Kitchen count (with their priority,
in-use state and target offset in the room list), the group reads 64 °F against a 70-ish target, the thermostat is
set 4 °F above the normal comfort target, and a 24-hour line shows the push next to the setting. When steering stands
down (away, observe only) the card says why in plain words. A zone with rooms that only give advice has no Steering
section. Display only: reading the card never writes to the thermostat.

Real Home Assistant: the real coordinator, the steering publisher the entities read, the chart log, and the
``/api/climate_advisor/rooms`` endpoint over real HTTP with a token.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests_ha.test_room_steering_1353 import DOWN_A, DOWNSTAIRS, _signals, _winter_house

pytestmark = pytest.mark.house


async def _rooms_body(house, hass_client, hass_admin_user) -> dict[str, Any]:
    refresh = await house.hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/app")
    client = await hass_client(house.hass.auth.async_create_access_token(refresh))
    resp = await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})
    assert resp.status == 200
    return await resp.json()


async def test_steering_on_the_card_matches_the_thermostat_and_the_entities(
    make_house, hass_client, hass_admin_user
) -> None:
    house, _engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    await house.advance(minutes=12)
    assert house.thermostat.setpoint_f == plain + 4.0, "precondition: steering at the cap"
    calls = len(house.calls)
    body = await _rooms_body(house, hass_client, hass_admin_user)
    assert len(house.calls) == calls, "reading the card never commands the thermostat"
    steering = body["steering"]
    assert steering["active"] is True and steering["reason"] is None
    assert steering["group"] == "heating" == _signals(house)["priority"]
    assert steering["comfort_target"] == pytest.approx(plain)
    assert steering["setpoint"] == pytest.approx(plain + 4.0) == pytest.approx(house.thermostat.setpoint_f)
    assert steering["offset"] == pytest.approx(4.0)
    heating = steering["groups"]["heating"]
    assert heating["average"] == pytest.approx(64.0) and heating["used_ids"] == ["a" * 32, "b" * 32]
    assert heating["target"] is not None
    assert steering["rooms"] == [{"id": "a" * 32, "drives": "heat"}, {"id": "b" * 32, "drives": "heat"}]
    # the per-room facts the card shows next to each steering room come from the same body
    by_id = {room["id"]: room for room in body["rooms"]}
    assert by_id["a" * 32]["settings"]["priority"] == "normal" and by_id["a" * 32]["name"] == "Living"
    # the 24-hour lines: what the chart log recorded, the push being the rooms' recorded offset (steer_f)
    history = steering["history"]
    assert history["hours"] == 24 and history["points"], "the chart log holds rows for the last minutes"
    for point in history["points"]:
        assert point["setpoint"] is not None and point["push"] is not None
    pushes = [point["push"] for point in history["points"]]
    assert pushes[0] == 0.0, "before the rooms steered: no push"
    assert pushes[-1] == pytest.approx(4.0) and history["points"][-1]["setpoint"] == pytest.approx(plain + 4.0)
    assert pytest.approx(2.0) in pushes, "the 2 F step is on the line, then the cap"


async def test_standing_down_the_card_says_why(make_house, hass_client, hass_admin_user) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    await house.advance(minutes=12)
    engine.set_occupancy_mode("away")
    await house.advance(minutes=2)
    steering = (await _rooms_body(house, hass_client, hass_admin_user))["steering"]
    assert steering["active"] is False and steering["reason"] == "away"
    assert steering["offset"] == 0.0 and _signals(house)["active"] == "off"


async def test_observe_only_and_no_room_reading_are_named(make_house, hass_client, hass_admin_user) -> None:
    house, engine, _plain = await _winter_house(make_house, DOWNSTAIRS)
    engine.dry_run = True
    await house.advance(minutes=5)
    steering = (await _rooms_body(house, hass_client, hass_admin_user))["steering"]
    assert steering["active"] is False and steering["reason"] == "observe_only"
    engine.dry_run = False
    for entity_id in (DOWN_A, "sensor.kitchen_temperature"):
        house.hass.states.async_set(entity_id, "unavailable", {})
    await house.advance(minutes=5)
    steering = (await _rooms_body(house, hass_client, hass_admin_user))["steering"]
    assert steering["active"] is False
    assert steering["reason"] == "no_room_counts", "the rooms are active but none reads: none counts"
    assert steering["groups"]["heating"]["average"] is None


async def test_advice_only_rooms_have_no_steering_section(make_house, hass_client, hass_admin_user) -> None:
    advice_only = [{key: value for key, value in room.items() if key != "drives"} for room in DOWNSTAIRS]
    house, _engine, _plain = await _winter_house(make_house, advice_only)
    body = await _rooms_body(house, hass_client, hass_admin_user)
    assert body["steering"] is None and len(body["rooms"]) == 2
