"""Real-HA tests for the Issue #1903 follow-up: the Rooms card's push line shows the rooms' own steering only.

Occupant story (brodybuster, #1353 / #1587): the downstairs rooms steer the heating by day; at night the bedroom
sensor keeps the sleep window and raises the heat for the bedroom. The card's 24-hour "Push" line used to be the
thermostat setting less the comfort target, so the bedroom's night raise looked like the rooms steering. Now each
chart log row of the zone records ``steer_f`` (the rooms' own offset then) and the push line reads it: the bedroom's
raise moves the setting line only. A row from before the field is a gap, never "not pushed". Rooms that only give
advice add nothing to the log.

Real Home Assistant: the real coordinator and engine, the chart log rows they write, and the
``/api/climate_advisor/rooms`` endpoint over real HTTP with a token.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests_ha.test_room_steering_1353 import BEDROOM, DOWNSTAIRS, _winter_house

pytestmark = pytest.mark.house


async def _steering(house, hass_client, hass_admin_user) -> dict[str, Any]:
    refresh = await house.hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/app")
    client = await hass_client(house.hass.auth.async_create_access_token(refresh))
    resp = await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})
    assert resp.status == 200
    return (await resp.json())["steering"]


def _rows(house) -> list[dict[str, Any]]:
    return house.coordinator.chart.log.raw_entries()


async def test_the_bedroom_sensors_night_raise_is_not_the_rooms_push(make_house, hass_client, hass_admin_user) -> None:
    house, engine, _plain = await _winter_house(
        make_house,
        DOWNSTAIRS,
        seed={BEDROOM: "60.0"},
        sleep_indoor_temp_entity=BEDROOM,
        start=datetime(2026, 1, 15, 22, 0, tzinfo=UTC),
    )
    await house.advance(minutes=45)
    status = engine.steering.remote_offset_state()
    assert status is not None and status.context == "sleep", "precondition: the bedroom sensor keeps the night"
    assert status.offset_f, "precondition: the cold bedroom raises the heat"
    rows = [row for row in _rows(house) if row.get("setpoint") is not None]
    raised = [row for row in rows if row.get("comfort_target") is not None and row["setpoint"] != row["comfort_target"]]
    assert raised, "precondition: the log holds rows with the bedroom's raise (the old line drew them as a push)"
    assert all(row.get("steer_f") == 0.0 for row in rows), "every row of a steering zone records the rooms' offset"
    steering = await _steering(house, hass_client, hass_admin_user)
    points = steering["history"]["points"]
    assert points and all(point["push"] == 0.0 for point in points), "the bedroom's raise is not on the push line"
    shown = [point["setpoint"] for point in points]
    assert any(value == pytest.approx(row["setpoint"], abs=0.05) for value in shown for row in raised), (
        "the setting line still shows the raised setting"
    )


async def test_the_rooms_steps_are_recorded_and_an_old_row_is_a_gap(make_house, hass_client, hass_admin_user) -> None:
    house, _engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    # A row from before the field (an older version wrote it): an offset held, no steer_f.
    old_ts = (datetime.fromisoformat(_rows(house)[0]["ts"]) - timedelta(hours=6)).isoformat()
    house.coordinator.chart.log.append(
        hvac="heating", fan=False, indoor=70.0, outdoor=30.0, setpoint=plain + 3.0, comfort_target=plain, ts=old_ts
    )
    await house.advance(minutes=12)
    assert house.thermostat.setpoint_f == plain + 4.0, "precondition: steering at the cap"
    recorded = [row["steer_f"] for row in _rows(house) if "steer_f" in row]
    assert recorded and recorded[-1] == pytest.approx(4.0) and 2.0 in recorded and 0.0 in recorded
    points = (await _steering(house, hass_client, hass_admin_user))["history"]["points"]
    assert points[0]["ts"] == datetime.fromisoformat(old_ts).astimezone(UTC).isoformat()
    assert points[0]["push"] is None, "a row from before the field is unknown, never 0 or +3"
    assert points[0]["setpoint"] == pytest.approx(plain + 3.0), "the setting line keeps it"
    assert [point["push"] for point in points[1:]][-1] == pytest.approx(4.0)
    assert all(point["push"] is not None for point in points[1:])


async def test_advice_only_rooms_write_no_steering_offset(make_house) -> None:
    advice_only = [{key: value for key, value in room.items() if key != "drives"} for room in DOWNSTAIRS]
    house, _engine, _plain = await _winter_house(make_house, advice_only)
    await house.advance(minutes=35)
    rows = _rows(house)
    assert rows and all("room_temps" in row for row in rows if row.get("indoor_sensors") is not None)
    assert all("steer_f" not in row for row in rows), "no steering room: the rows are unchanged"
