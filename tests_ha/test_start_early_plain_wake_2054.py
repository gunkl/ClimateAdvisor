"""Issue #2054 in a real Home Assistant: homes coming from 1.0.115 with "Start Early for Wake-up" saved.

Occupant view: on without an Awake Schedule it used to do nothing; now the house is comfortable at the plain Wake-up
Time. Off, the thermostat gets exactly what it got before. A deleted schedule hands over to the plain time.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from tests_ha.house.sim_profile import SimProfile

pytestmark = [pytest.mark.house, pytest.mark.tz_sensitive]

LA = "America/Los_Angeles"
# As 1.0.115 saved them: the plain times and temperatures, and the switch.
SAVED = {
    "wake_time": "06:30:00",
    "sleep_time": "22:30:00",
    "comfort_heat": 68.0,
    "comfort_cool": 77.0,
    "sleep_heat": 64.0,
    "sleep_cool": 77.0,
}


async def _house(make_house, *, start=datetime(2026, 1, 15, 4, 30, tzinfo=UTC), units="us", **config):
    return await make_house(
        profile="closed_loop",
        start=start,
        initial_indoor_f=64.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        units=units,
        time_zone=LA if start.month in (3, 11) else "UTC",
        sim_config=SimProfile(heat_rate=12.0).to_sim_config(),
        ca_config={**SAVED, **config},
    )


def _setpoint(house) -> int:
    return round(house.thermostat.setpoint_f)


async def _until(house, hour: int, minute: int) -> None:
    now = dt_util.now()
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    await house.advance_to(dt_util.as_utc(at))


@pytest.mark.parametrize("units", ["us", "metric"])
async def test_the_house_is_warm_at_the_plain_wake_up_time(make_house, units):
    house = await _house(make_house, units=units, awake_start_early=True)
    coord = house.coordinator
    await _until(house, 5, 20)
    (plan,) = coord.early.planned_steps()
    assert (plan[1].hour, plan[1].minute) == (6, 30) and plan[2] == "heat"
    assert _setpoint(house) == 64
    await _until(house, 5, 55)
    assert _setpoint(house) == 68 and coord._compute_automation_status().code == "early_start"
    began = coord.early.running.start_at

    await house.restart()  # in the middle of the warm-up
    coord = house.coordinator
    assert coord.early.running is not None and coord.early.running.start_at == began
    for minute in (15, 29, 31, 45):
        await _until(house, 6, minute)
        assert _setpoint(house) == 68, minute
        assert minute < 29 or house.thermostat.indoor_f >= 66.0  # within the thermostat's own swing by the wake-up
    assert coord.early.running is None and not coord.automation_engine._manual_override_active


@pytest.mark.parametrize("saved", [{}, {"awake_start_early": False}], ids=["never_set", "off"])
async def test_off_the_night_is_exactly_as_before(make_house, saved):
    house = await _house(make_house, **saved)
    coord = house.coordinator
    for hour, minute, setpoint in ((5, 0, 64), (5, 50, 64), (6, 28, 64), (6, 32, 68)):
        await _until(house, hour, minute)
        assert _setpoint(house) == setpoint, (hour, minute)
        assert coord.early.starts is None and "_early_start_live" not in coord.config
        assert "early_start" not in coord._build_state_dict()
        assert hour < 6 or minute > 30 or house.thermostat.indoor_f < 66.0


async def test_turned_off_during_the_warm_up_the_sleep_temperature_is_back(make_house, hass):
    house = await _house(make_house, awake_start_early=True)
    await _until(house, 5, 55)
    assert _setpoint(house) == 68
    hass.config_entries.async_update_entry(house.ca_entry, data={**house.ca_entry.data, "awake_start_early": False})
    await house.advance(minutes=2)
    assert _setpoint(house) == 64 and house.coordinator.early.starts is None


async def test_a_deleted_awake_schedule_goes_on_with_the_plain_time(make_house, hass):
    """The second group: schedule and switch on, and the schedule is deleted. Early starts used to stop."""
    days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    block = [{"from": "07:30:00", "to": "22:00:00"}]
    config = {"schedule": {"awake": {"name": "Awake", **dict.fromkeys(days, block)}}}
    house = await _house(make_house)
    assert await async_setup_component(hass, "schedule", config)
    await house._drain()
    hass.config_entries.async_update_entry(
        house.ca_entry,
        data={**house.ca_entry.data, "awake_schedule_entity": "schedule.awake", "awake_start_early": True},
    )
    await house.advance(minutes=1)
    coord = house.coordinator
    (plan,) = coord.early.planned_steps()
    assert (plan[1].hour, plan[1].minute) == (7, 30)
    await hass.data["entity_components"]["schedule"].async_remove_entity("schedule.awake")
    await house.advance(minutes=20)
    assert not coord.awake.sets_the_times
    (plan,) = coord.early.planned_steps()
    assert (plan[1].hour, plan[1].minute) == (6, 30)
    await _until(house, 5, 55)
    assert _setpoint(house) == 68


@pytest.mark.parametrize(
    ("start", "wake"),  # up at 04:30, winter time in autumn and summer time in spring
    [
        pytest.param(datetime(2026, 11, 1, 7, 30, tzinfo=UTC), datetime(2026, 11, 1, 12, 30, tzinfo=UTC), id="autumn"),
        pytest.param(datetime(2026, 3, 8, 7, 30, tzinfo=UTC), datetime(2026, 3, 8, 11, 30, tzinfo=UTC), id="spring"),
    ],
)
async def test_the_nights_the_clocks_change(make_house, start, wake):
    """Underfloor, up at 04:30: three real hours ahead, one start, and no step back to the sleep temperature."""
    house = await _house(
        make_house, start=start, awake_start_early=True, wake_time="04:30:00", heating_system="underfloor"
    )
    coord = house.coordinator
    seen = []
    while dt_util.utcnow() < wake + timedelta(minutes=10):
        await house.advance(minutes=5)
        seen.append(((wake - dt_util.utcnow()).total_seconds() / 60, _setpoint(house)))
    warm = [left for left, setpoint in seen if setpoint == 68]
    assert 170 <= warm[0] <= 185
    assert all(setpoint == 68 for left, setpoint in seen if left <= warm[0])
    assert coord.early.running is None


async def test_a_bedtime_inside_the_repeated_hour_is_no_worse_with_an_early_start(make_house):
    """Bed at 01:30, up at 05:00: the hour that comes twice reads awake again (as before). Once warming up starts, the
    comfort temperature stays until the wake-up."""
    house = await _house(
        make_house,
        start=datetime(2026, 11, 1, 7, 30, tzinfo=UTC),
        awake_start_early=True,
        sleep_time="01:30:00",
        wake_time="05:00:00",
        heating_system="underfloor",
    )
    wake = dt_util.as_utc(dt_util.now().replace(hour=5, minute=0, second=0, microsecond=0, fold=0))
    began = None
    while dt_util.utcnow() < wake:
        await house.advance(minutes=5)
        if began is None and house.coordinator.early.running is not None:
            began = (wake - dt_util.utcnow()).total_seconds() / 60
        elif began is not None:
            assert _setpoint(house) == 68, dt_util.now()
    assert began is not None and 170 <= began <= 185
