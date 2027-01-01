"""Issue #1587 (Release 5, steps 2 and 3): rooms judged against their own targets, and priority steering, in real HA.

Occupant story: the owner keeps the bedroom 2 °F cooler (target offset -2), the guest room has an "in use" helper that
is off while nobody stays, and the kids' room is High priority. Each room's "comfort demand" sensor now says whether
that room is comfortable by ITS target, shows the target, and counts today's minutes outside it; an empty guest room is
judged with the 2 °F Empty Room Margin. While the house is away, rooms are ignored: only the setback applies. Rooms that
steer the thermostat steer for their own targets, and the High priority room wins when the rooms disagree.

Real Home Assistant: the real coordinator, sensor platform, state machine, frozen clock (``house.advance``), the
occupancy toggle, the steering loop and its timers, and the Rooms panel's HTTP view.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

pytestmark = pytest.mark.house

CA_DOMAIN = "climate_advisor"
MAIN = "sensor.hall_temperature"
BEDROOM = "sensor.bedroom_temperature"
GUEST = "sensor.guest_temperature"
GUEST_IN_USE = "input_boolean.guest_room_in_use"
BEDROOM_ID = "b" * 32
GUEST_ID = "c" * 32
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}


def _rooms(**bedroom: Any) -> list[dict[str, Any]]:
    return [
        {"id": BEDROOM_ID, "name": "Bedroom", "sensor": BEDROOM, "target_offset": -2.0, **bedroom},
        {"id": GUEST_ID, "name": "Guest", "sensor": GUEST, "in_use_entity": GUEST_IN_USE},
    ]


async def _house(make_house, **ca: Any):
    house = await make_house(
        profile="scripted",
        initial_indoor_f=72.0,
        extra_states={MAIN: "72.0", BEDROOM: "72.0", GUEST: "72.0", GUEST_IN_USE: "off"},
        ca_config={"indoor_temp_source": "sensor", "indoor_temp_entity": MAIN, "rooms": _rooms(), **ca},
    )
    for entity_id in (MAIN, BEDROOM, GUEST):
        house.hass.states.async_set(entity_id, house.hass.states.get(entity_id).state, _TEMP_F)
    await house.advance(minutes=1)
    return house


def _demand(house, room_id: str):
    unique_id = f"{house.ca_entry.entry_id}_room_{room_id}_demand"
    entity_id = er.async_get(house.hass).async_get_entity_id("sensor", CA_DOMAIN, unique_id)
    assert entity_id is not None
    return house.hass.states.get(entity_id)


def _band(house) -> tuple[float, float]:
    return float(house.sensor("heat_threshold").state), float(house.sensor("cool_threshold").state)


async def _set(house, entity_id: str, value: str, attrs: dict[str, Any] | None = None) -> None:
    house.hass.states.async_set(entity_id, value, _TEMP_F if attrs is None else attrs)
    await house._drain()


async def test_a_room_is_judged_against_its_own_target_and_shows_it(make_house) -> None:
    house = await _house(make_house)
    low, high = _band(house)
    await house.advance(minutes=11)  # past the minimum hold of the first answer
    # 1.5 F below the zone's floor: the zone would call it cold, but the bedroom's own target is 2 F lower.
    await _set(house, BEDROOM, f"{low - 1.5:.1f}")
    state = _demand(house, BEDROOM_ID)
    assert state.state == "satisfied", state.attributes
    assert state.attributes["target"] == {"low": low - 2.0, "high": high - 2.0}
    assert (state.attributes["target_low"], state.attributes["target_high"]) == (low - 2.0, high - 2.0)
    await _set(house, BEDROOM, f"{low - 3.0:.1f}")
    state = _demand(house, BEDROOM_ID)
    assert state.state == "heat_needed" and state.attributes["delta"] == pytest.approx(-1.0)


async def test_an_empty_room_gets_the_margin_and_follows_its_in_use_helper(make_house) -> None:
    house = await _house(make_house)
    low, high = _band(house)
    await house.advance(minutes=11)
    await _set(house, GUEST, f"{low - 1.5:.1f}")
    state = _demand(house, GUEST_ID)
    assert state.state == "satisfied", "an empty guest room 1.5 F short is inside the 2 F margin"
    assert (state.attributes["target_low"], state.attributes["target_high"]) == (low - 2.0, high + 2.0)
    assert state.attributes["target"] == {"low": low, "high": high}, "its target itself is the zone's range"
    house.hass.states.async_set(GUEST_IN_USE, "on")  # a guest arrives: the room is judged at once
    await house._drain()
    assert _demand(house, GUEST_ID).state == "heat_needed"
    house.hass.states.async_set(GUEST_IN_USE, "unavailable")
    await house.advance(minutes=11)
    assert _demand(house, GUEST_ID).state == "heat_needed", "a helper that cannot be read counts as in use"


async def test_the_comfort_minutes_count_time_outside_its_own_target(make_house) -> None:
    house = await _house(make_house)
    low, _high = _band(house)
    assert _demand(house, BEDROOM_ID).attributes["minutes_outside_target"] == 0
    await house.advance(minutes=11)
    await _set(house, BEDROOM, f"{low - 4.0:.1f}")
    assert _demand(house, BEDROOM_ID).state == "heat_needed"
    for _ in range(4):
        await house.advance(minutes=5)
        await _set(house, BEDROOM, f"{low - 4.0:.1f}")  # the sensor keeps reporting
    minutes = _demand(house, BEDROOM_ID).attributes["minutes_outside_target"]
    assert 19 <= minutes <= 21, minutes
    await _set(house, BEDROOM, f"{low - 1.0:.1f}")
    await house.advance(minutes=30)
    after = _demand(house, BEDROOM_ID)
    assert after.state == "satisfied"
    assert after.attributes["minutes_outside_target"] <= minutes + 1, "time inside its own target does not count"


async def test_away_ignores_rooms_only_the_setback_applies(make_house) -> None:
    house = await _house(make_house, home_toggle_entity="input_boolean.home")
    house.hass.states.async_set("input_boolean.home", "on")
    await house.advance(minutes=5)
    assert _demand(house, BEDROOM_ID).attributes["target"] is not None
    house.hass.states.async_set("input_boolean.home", "off")
    await house.advance(minutes=20)  # the away grace, then the setback
    assert house.coordinator._occupancy_mode == "away"
    low, high = _band(house)
    for room_id in (BEDROOM_ID, GUEST_ID):
        state = _demand(house, room_id)
        assert state.attributes["target"] is None, "away: the rooms' own targets do not apply"
        assert (state.attributes["target_low"], state.attributes["target_high"]) == (low, high), "the setback itself"
        assert state.attributes["band_context"] in ("away", "tou_expansion")
    before = _demand(house, BEDROOM_ID).attributes["minutes_outside_target"]
    await _set(house, BEDROOM, f"{low - 3.0:.1f}")
    await house.advance(minutes=11)
    await _set(house, BEDROOM, f"{low - 3.0:.1f}")
    await house.advance(minutes=20)
    state = _demand(house, BEDROOM_ID)
    assert state.state == "heat_needed", "below the setback still shows (pipes, pets)"
    assert state.attributes["minutes_outside_target"] == before, "no comfort minutes while rooms are ignored"


async def test_the_rooms_panel_carries_each_rooms_target_in_use_and_minutes(
    make_house, hass_client, hass_admin_user
) -> None:
    house = await _house(make_house)
    low, high = _band(house)
    refresh = await house.hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/app")
    client = await hass_client(house.hass.auth.async_create_access_token(refresh))
    body = await (await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})).json()
    bedroom, guest = body["rooms"]
    assert bedroom["target"] == {"low": low - 2.0, "high": high - 2.0} and bedroom["in_use"] is True
    assert guest["in_use"] is False and guest["minutes_outside_target"] == 0


# --------------------------------------------------------------------------------------------- priority steering

DOWN_A = "sensor.living_temperature"
DOWN_B = "sensor.kitchen_temperature"
KIDS_IN_USE = "input_boolean.kids_room_in_use"
_WINTER = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)


def _steer(room_id: str, name: str, sensor: str, **extra: Any) -> dict[str, Any]:
    return {"id": room_id * 32, "name": name, "sensor": sensor, "drives": "heat", **extra}


async def _winter_house(make_house, rooms: list[dict[str, Any]], values: dict[str, str]):
    async def _before(house) -> None:
        for entity_id, value in values.items():
            house.hass.states.async_set(entity_id, value, {} if entity_id.startswith("input_boolean.") else _TEMP_F)

    house = await make_house(
        fan="hvac_fan",
        contacts=[],
        startup="settled",
        profile="scripted",
        start=_WINTER,
        initial_indoor_f=72.0,
        outdoor_f=30.0,
        high_f=38.0,
        low_f=22.0,
        initial_hvac_mode="heat",
        before_ca_setup=_before,
        ca_config={
            "sleep_time": "20:30",
            "wake_time": "06:30",
            "manual_grace_seconds": 3600,
            "override_confirm_seconds": 60,
            "fan_min_runtime_per_hour": 0,
            "rooms": rooms,
        },
    )
    engine = house.coordinator.automation_engine
    plain = engine._remote_target_f
    assert plain is not None, "precondition: CA wrote the day's comfort floor"
    return house, engine, float(plain)


def _raises(house, since: int, plain: float) -> list[float]:
    steps: list[float] = []
    for c in house.calls[since:]:
        if c.origin.startswith("ca:") and c.domain == "climate" and c.service == "set_temperature":
            w = c.data["temperature"]
            if w > plain and (not steps or steps[-1] != w):
                steps.append(w)
    return steps


async def test_a_high_priority_room_wins_when_the_rooms_disagree(make_house) -> None:
    rooms = [_steer("a", "Kids", DOWN_A, priority="high"), _steer("b", "Kitchen", DOWN_B)]
    house, engine, plain = await _winter_house(make_house, rooms, {DOWN_A: "71.0", DOWN_B: "62.0"})
    first = len(house.calls)
    await house.advance(minutes=20)
    assert not _raises(house, first, plain), "the warm kids' room (High) wins over the cold kitchen"
    view = engine.steering.room_steering_view()
    assert view.heating.used_ids == ("a" * 32,) and view.heating.average_f == pytest.approx(71.0)


async def test_equal_priorities_are_averaged_as_before(make_house) -> None:
    rooms = [_steer("a", "Kids", DOWN_A), _steer("b", "Kitchen", DOWN_B)]
    house, engine, plain = await _winter_house(make_house, rooms, {DOWN_A: "71.0", DOWN_B: "62.0"})
    first = len(house.calls)
    await house.advance(minutes=12)
    assert _raises(house, first, plain), "the 66.5 F average is cold: heating is steered up"
    assert engine.steering.room_steering_view().heating.average_f == pytest.approx(66.5)


async def test_a_room_steers_for_its_own_target(make_house) -> None:
    """A room kept 4 F cooler, reading 4 F under the zone's floor, is on its own target: no raise."""
    rooms = [_steer("a", "Den", DOWN_A, target_offset=-4.0)]
    house, engine, plain = await _winter_house(make_house, rooms, {DOWN_A: "66.0"})
    _set_value = f"{plain - 4.0:.1f}"
    house.hass.states.async_set(DOWN_A, _set_value, _TEMP_F)
    first = len(house.calls)
    await house.advance(minutes=20)
    assert not _raises(house, first, plain)
    assert engine.steering.room_steering_view().heating.average_f == pytest.approx(plain)


async def test_an_empty_room_steers_only_once_it_drifts_past_the_margin(make_house) -> None:
    rooms = [_steer("a", "Kids", DOWN_A, in_use_entity=KIDS_IN_USE)]
    house, engine, plain = await _winter_house(make_house, rooms, {DOWN_A: "70.0", KIDS_IN_USE: "off"})
    house.hass.states.async_set(DOWN_A, f"{plain - 1.5:.1f}", _TEMP_F)
    first = len(house.calls)
    await house.advance(minutes=20)
    assert not _raises(house, first, plain), "an empty room 1.5 F short is not chased"
    assert engine.steering.room_steering_view().heating.used_ids == ()
    house.hass.states.async_set(DOWN_A, f"{plain - 4.0:.1f}", _TEMP_F)
    first = len(house.calls)
    await house.advance(minutes=12)
    assert _raises(house, first, plain), "4 F short is past the 2 F margin: it never freezes"


async def _cold_bedroom_for_twenty_minutes(house) -> int:
    low, _high = _band(house)
    await house.advance(minutes=11)
    await _set(house, BEDROOM, f"{low - 4.0:.1f}")
    for _ in range(4):
        await house.advance(minutes=5)
        await _set(house, BEDROOM, f"{low - 4.0:.1f}")
    minutes = int(_demand(house, BEDROOM_ID).attributes["minutes_outside_target"])
    assert 19 <= minutes <= 21, minutes
    return minutes


async def test_today_s_comfort_minutes_survive_a_restart(make_house) -> None:
    """Owner decision on #1587: a restart continues today's count; the time Home Assistant was down is not counted."""
    house = await _house(make_house)
    before = await _cold_bedroom_for_twenty_minutes(house)
    await house.restart(settle=False, down_for_seconds=600)
    after = int(_demand(house, BEDROOM_ID).attributes["minutes_outside_target"])
    assert before <= after <= before + 1, (before, after)
    low, _high = _band(house)
    for _ in range(2):
        await house.advance(minutes=5)
        await _set(house, BEDROOM, f"{low - 4.0:.1f}")
    assert int(_demand(house, BEDROOM_ID).attributes["minutes_outside_target"]) >= before + 9, "it keeps counting"
    saved = house.coordinator._build_state_dict()["room_comfort"]
    assert saved["day"] == dt_util.now().date().isoformat() and set(saved["minutes"]) == {BEDROOM_ID, GUEST_ID}


async def test_a_restart_on_a_new_day_starts_the_count_at_zero(make_house) -> None:
    house = await _house(make_house)
    await _cold_bedroom_for_twenty_minutes(house)
    now = dt_util.now()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    await house.restart(settle=False, down_for_seconds=(midnight - now).total_seconds() + 120)
    low, _high = _band(house)
    await _set(house, BEDROOM, f"{low - 4.0:.1f}")
    assert int(_demand(house, BEDROOM_ID).attributes["minutes_outside_target"]) <= 1
