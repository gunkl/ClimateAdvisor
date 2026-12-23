"""Issue #1943 in a real Home Assistant: "why is it cooler right now?" at night, in both units.

Occupant view: the assistant says the zone is on its night temperatures exactly while the thermostat is told them:
not after a change by hand, not while away, and by the awake schedule's night, not the saved bedtime.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.llm import _describe
from tests_ha.test_linked_zones_1986 import _link, _reload
from tests_ha.test_zone_param_1418 import _add_zone
from tools.tz_unit_matrix import ha_time_zone_name

pytestmark = pytest.mark.house
NOON = datetime(2026, 1, 15, 12, 0, tzinfo=ZoneInfo(ha_time_zone_name() or "UTC")).astimezone(UTC)
UNITS = [("us", 62.0, 78.0), ("metric", 17.0, 26.0)]


async def _night_house(make_house, units, heat, cool, *, asleep=True, before_ca_setup=None, **config):
    in_f = (lambda t: t) if units == "us" else (lambda t: t * 9 / 5 + 32)
    bed, wake = ("10:00:00", "18:00:00") if asleep else ("22:00:00", "06:00:00")  # it is noon
    return await make_house(
        start=NOON,
        initial_indoor_f=66.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        units=units,
        before_ca_setup=before_ca_setup,
        ca_config={
            "sleep_time": bed,
            "wake_time": wake,
            "comfort_heat": 70.0,
            "comfort_cool": 76.0,
            "sleep_heat": in_f(heat),
            "sleep_cool": in_f(cool),
            **config,
        },
    )


@pytest.mark.parametrize(("units", "heat", "cool"), UNITS)
async def test_true_only_while_the_thermostat_is_told_the_night_temperature(make_house, units, heat, cool):
    house = await _night_house(make_house, units, heat, cool)
    await house.advance(minutes=31)
    told = _describe(house.hass, house.ca_entry)
    assert told["night_temperatures"] == {
        "apply_now": True,
        "heat": pytest.approx(heat, abs=0.05),
        "cool": pytest.approx(cool, abs=0.05),
    }
    want_f = heat if units == "us" else heat * 9 / 5 + 32
    assert house.thermostat.setpoint_f == pytest.approx(want_f, abs=0.6)
    assert told["aiming_for"] == pytest.approx(heat, abs=0.1)
    calls = len(house.calls)
    assert _describe(house.hass, house.ca_entry) and len(house.calls) == calls, "asking changes nothing"

    engine = house.coordinator.automation_engine
    engine._manual_override_active = True
    told = _describe(house.hass, house.ca_entry)
    assert told["night_temperatures"] == {"apply_now": False} and any("by hand" in h for h in told["holds"])
    engine._manual_override_active = False

    engine.set_occupancy_mode("away")
    house.coordinator._occupancy_mode = "away"
    assert _describe(house.hass, house.ca_entry)["night_temperatures"] == {"apply_now": False}


@pytest.mark.parametrize(("units", "heat", "cool"), UNITS)
async def test_the_awake_schedule_decides_the_night_not_the_saved_bedtime(make_house, units, heat, cool):
    """Bedtime is 14:00 in the schedule picked for wake-up and bedtime (a night shift), 22:00 in the saved times."""
    days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    blocks = {d: [{"from": "00:05:00", "to": "14:00:00"}] for d in days}

    async def schedule_first(house) -> None:
        assert await async_setup_component(house.hass, "schedule", {"schedule": {"awake": {"name": "Awake", **blocks}}})

    house = await _night_house(
        make_house,
        units,
        heat,
        cool,
        asleep=False,
        awake_schedule_entity="schedule.awake",
        before_ca_setup=schedule_first,
    )
    try:
        await house.advance(minutes=31)
        assert _describe(house.hass, house.ca_entry)["night_temperatures"] == {"apply_now": False}
        await house.advance(hours=2, minutes=5)  # 14:36
        assert house.coordinator.awake.sets_the_times
        night = _describe(house.hass, house.ca_entry)["night_temperatures"]
        assert night["apply_now"] is True and night["heat"] == pytest.approx(heat, abs=0.05)
        assert house.thermostat.setpoint_f == pytest.approx(heat if units == "us" else heat * 9 / 5 + 32, abs=0.6)
    finally:
        await house.hass.data["entity_components"]["schedule"].async_remove_entity("schedule.awake")


@pytest.mark.parametrize(("units", "sleep_cool"), [("us", 78.0), ("metric", 26.0)])
async def test_an_overnight_pre_cool_is_a_cooler_night_temperature(make_house, units, sleep_cool):
    tz = ZoneInfo(ha_time_zone_name() or "UTC")

    async def hot_tomorrow(house) -> None:
        house.weather.set_conditions(tomorrow_high_f=99.0)

    house = await make_house(
        units=units,
        profile="scripted",
        start=datetime(2026, 7, 15, 18, 0, tzinfo=tz).astimezone(UTC),
        initial_indoor_f=80.0,
        high_f=84.0,
        low_f=62.0,
        before_ca_setup=hot_tomorrow,
        ca_config={
            "sleep_time": "22:30:00",
            "wake_time": "06:30:00",
            "sleep_cool": sleep_cool if units == "us" else sleep_cool * 9 / 5 + 32,
        },
    )
    await house.advance(minutes=10)
    await house.advance_to(datetime(2026, 7, 15, 23, 59, 30, tzinfo=tz).astimezone(UTC))
    house.weather.set_conditions(high_f=99.0, low_f=70.0, tomorrow_high_f=75.0)  # the hot day is now today
    house.weather.async_write_ha_state()
    await house.advance_to(datetime(2026, 7, 16, 3, 5, tzinfo=tz).astimezone(UTC))
    assert house.coordinator.automation_engine._pre_cool_band_in_force_now() is not None
    told = _describe(house.hass, house.ca_entry)
    night = told["night_temperatures"]
    assert night["apply_now"] is True and night["cool"] < sleep_cool - 0.5
    assert night["cool"] == pytest.approx(told["aiming_for"], abs=0.1)


@pytest.mark.parametrize(("units", "heat", "cool"), UNITS)
async def test_an_arrival_at_night_gets_the_night_temperatures_in_a_linked_room_too(make_house, units, heat, cool):
    """Issues #1981 / #1986: everybody is away and somebody is expected during the sleep hours."""
    house = await _night_house(make_house, units, heat, cool, home_toggle_entity="input_boolean.home")
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, "Bedroom", 66.0, 78.0)
    try:
        hass.states.async_set("input_boolean.home", "off")
        times = {k: main.data[k] for k in ("sleep_time", "wake_time", "sleep_heat", "sleep_cool")}
        hass.config_entries.async_update_entry(room, data={**room.data, **times})
        await _reload(hass, room)
        await _link(hass, room, linked_main_zone=main.entry_id)
        await house.advance(minutes=20)
        for entry in (main, room):
            told = _describe(hass, entry)
            assert told["occupancy"] == "away" and told["night_temperatures"] == {"apply_now": False}

        now = dt_util.now()
        await hass.services.async_call(
            "climate_advisor",
            "set_arrival_window",
            {"entry_id": main.entry_id, "earliest": now, "latest": now + timedelta(hours=2)},
            blocking=True,
            return_response=True,
        )
        await house.advance(minutes=6)
        for entry in (main, room):
            told = _describe(hass, entry)
            assert told["occupancy"] == "away" and told["arrival_window"]["state"] == "preparing"
            assert told["night_temperatures"] == {
                "apply_now": True,
                "heat": pytest.approx(heat, abs=0.05),
                "cool": pytest.approx(cool, abs=0.05),
            }
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
