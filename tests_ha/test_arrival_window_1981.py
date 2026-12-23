"""Issue #1981: the arrival window through the real actions of a real Home Assistant, on a simulated house.

Occupant view: everyone is away and the house sits at 60 F. "Home between ... and ..." is said once; the room is
comfortable by then, and goes back to Away when nobody comes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from tests_ha.test_zone_param_1418 import _add_zone

pytestmark = pytest.mark.house
CONFIG = {
    "wake_time": "00:00:00",
    "sleep_time": "23:59:00",
    "comfort_heat": 68.0,
    "comfort_cool": 77.0,
    "setback_heat": 60.8,
    "setback_cool": 82.4,
    "home_toggle_entity": "input_boolean.home",
}


async def _house(make_house, units, **config):
    house = await make_house(
        profile="closed_loop",
        start=datetime(2026, 1, 15, 18, 0, tzinfo=UTC),
        initial_indoor_f=62.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        units=units,
        ca_config=CONFIG | config,
    )
    house.hass.states.async_set("input_boolean.home", "off")
    await house.advance(minutes=25)  # leaving counts after 15 minutes
    assert house.coordinator._occupancy_mode == "away"
    return house


async def _call(house, action, **data):
    return await house.hass.services.async_call(
        "climate_advisor", action, {"entry_id": house.ca_entry.entry_id, **data}, blocking=True, return_response=True
    )


@pytest.mark.parametrize("units", ["us", "metric"])
async def test_the_empty_house_is_ready_and_goes_back(make_house, units):
    house = await _house(make_house, units)
    coord, now = house.coordinator, dt_util.now().replace(second=0, microsecond=0)
    first, last = now + timedelta(minutes=140), now + timedelta(minutes=170)
    # a time without a zone is the home's own, as the action editor sends it
    answer = await _call(
        house, "set_arrival_window", earliest=first.strftime("%Y-%m-%d %H:%M:%S"), latest=last.isoformat()
    )
    window = answer["arrival_window"]
    assert datetime.fromisoformat(window["earliest"]) == first and window["state"] == "set"
    assert window["home_learned_well_enough"] is False  # its times are estimates
    assert round(house.thermostat.setpoint_f) == 61
    await house.advance(minutes=120)
    assert coord.arrival.preparing and round(house.thermostat.setpoint_f) == 68
    assert coord._compute_automation_status().code == "arrival"
    await house.advance(minutes=55)
    assert round(house.thermostat.setpoint_f) == 68  # inside the 15 minutes after the window
    await house.advance(minutes=20)
    assert coord.arrival.window is None and round(house.thermostat.setpoint_f) == 61
    assert not coord.automation_engine._manual_override_active


async def test_coming_home_ends_it_and_bad_windows_are_refused(make_house):
    house = await _house(make_house, "us")
    now = dt_util.now()
    with pytest.raises(ServiceValidationError) as wide:
        await _call(house, "set_arrival_window", earliest=now, latest=now + timedelta(hours=13))
    assert wide.value.translation_key == "arrival_window_wide"
    await _call(house, "set_arrival_window", earliest=now, latest=now + timedelta(hours=3))
    await house.advance(minutes=5)
    assert house.coordinator.arrival.preparing and round(house.thermostat.setpoint_f) == 68
    house.hass.states.async_set("input_boolean.home", "on")
    await house.advance(minutes=10)
    assert house.coordinator._occupancy_mode == "home" and house.coordinator.arrival.window is None
    assert round(house.thermostat.setpoint_f) == 68
    assert (await _call(house, "clear_arrival_window"))["cleared"] is False


def _setpoint_commands(house):
    return [c for c in house.calls if c.domain == "climate" and c.service in ("set_temperature", "set_hvac_mode")]


async def test_the_heading_home_button_pressed_again_with_a_new_estimate(make_house):
    """The travel time changes on the way: the window moves, the heating goes on and nothing is sent twice."""
    house = await _house(make_house, "us")
    coord, now = house.coordinator, dt_util.now()
    first = await _call(
        house, "set_arrival_window", earliest=now + timedelta(minutes=20), latest=now + timedelta(minutes=80)
    )
    window = first["arrival_window"]
    assert window["state"] == "preparing" and window["comfortable_at"] is not None  # 20 minutes is too short
    await house.advance(minutes=5)
    assert round(house.thermostat.setpoint_f) == 68
    commands = len(_setpoint_commands(house))
    for minutes in (35, 25, 50):
        again = dt_util.now()
        moved = await _call(
            house,
            "set_arrival_window",
            earliest=again + timedelta(minutes=minutes),
            latest=again + timedelta(minutes=minutes + 60),
        )
        assert moved["arrival_window"]["state"] == "preparing"
        assert moved["arrival_window"]["start"] == window["start"]
        assert coord.data["automation_status"].code == "arrival"
        for _ in range(5):
            await house.advance(minutes=1)
            assert round(house.thermostat.setpoint_f) == 68 and house.thermostat.mode == "heat"
    assert len(_setpoint_commands(house)) == commands
    assert not coord.automation_engine._manual_override_active


async def test_the_button_pressed_at_home_or_just_after_leaving(make_house):
    house = await _house(make_house, "us")
    house.hass.states.async_set("input_boolean.home", "on")
    await house.advance(minutes=10)
    now = dt_util.now()
    await _call(house, "set_arrival_window", earliest=now + timedelta(minutes=30), latest=now + timedelta(minutes=90))
    assert house.coordinator.arrival.window is not None and not house.coordinator.arrival.preparing
    house.hass.states.async_set("input_boolean.home", "off")
    for _ in range(30):  # through the 15-minute away delay and past it
        await house.advance(minutes=1)
        assert round(house.thermostat.setpoint_f) in (61, 68)
    assert house.coordinator._occupancy_mode == "away"
    await house.advance(minutes=5)
    assert house.coordinator.arrival.preparing and round(house.thermostat.setpoint_f) == 68
    await house.advance(minutes=80)
    assert house.coordinator.arrival.window is None and round(house.thermostat.setpoint_f) == 61


async def test_a_completely_off_thermostat_is_on_for_the_arrival_only(make_house):
    """Issue #1985: completely off while nobody is home; expected at a time, it warms the house and rests again."""
    house = await _house(make_house, "us", away_strategy_main="full_off_away_vacation")
    assert house.thermostat.mode == "off"
    now = dt_util.now()
    await _call(house, "set_arrival_window", earliest=now + timedelta(minutes=150), latest=now + timedelta(minutes=160))
    await house.advance(minutes=20)
    assert house.thermostat.mode == "off"
    await house.advance(minutes=120)
    assert house.thermostat.mode == "heat" and round(house.thermostat.setpoint_f) == 68
    await house.advance(minutes=40)
    assert house.coordinator.arrival.window is None and house.thermostat.mode == "off"


async def test_a_linked_room_gets_ready_for_the_main_zones_window(make_house):
    """The window is set once, on the main zone; its room has it too, also after either zone is loaded again."""
    house = await _house(make_house, "us")
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, "Bedroom", 66.0, 78.0)

    async def _reload(entry):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    def _room_window():
        return room.runtime_data.arrival.window

    try:
        hass.config_entries.async_update_entry(room, data={**room.data, "linked_main_zone": main.entry_id})
        await _reload(room)
        assert room.runtime_data._occupancy_mode == "away"
        now = dt_util.now()
        await _call(house, "set_arrival_window", earliest=now + timedelta(hours=6), latest=now + timedelta(hours=8))
        latest = main.runtime_data.arrival.window.latest
        assert _room_window().latest == latest and room.runtime_data.arrival.to_state() is None
        await _reload(room)
        assert _room_window().latest == latest
        await _reload(main)
        assert main.runtime_data.arrival.window.latest == latest and _room_window().latest == latest
        assert main.runtime_data.arrival._followers == [room.runtime_data.arrival]
        await _call(house, "clear_arrival_window")
        assert _room_window() is None
        await _call(house, "set_arrival_window", earliest=now + timedelta(hours=6), latest=now + timedelta(hours=8))
        assert _room_window() is not None
        await hass.config_entries.async_set_disabled_by(main.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        assert _room_window() is None  # its own again
        await hass.config_entries.async_set_disabled_by(main.entry_id, None)
        await hass.async_block_till_done()
        assert _room_window().latest == latest
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
