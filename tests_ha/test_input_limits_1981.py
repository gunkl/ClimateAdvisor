"""Dates and temperatures that aren't valid are refused, and a zone that has one saved still loads and heats.

Real Home Assistant: the real actions, number entities, config entry, state file and simulated thermostat.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from tests_ha.test_arrival_window_1981 import _call, _house
from tests_ha.test_linked_zones_1986 import _link, _reload
from tests_ha.test_temperature_entities_1915 import _house as _home
from tests_ha.test_temperature_entities_1915 import _set
from tests_ha.test_zone_param_1418 import _add_zone
from tools.tz_unit_matrix import ha_time_zone_name

pytestmark = pytest.mark.house


async def test_an_arrival_window_is_at_most_360_days_ahead(make_house):
    house = await _house(make_house, "us")
    coord, now = house.coordinator, dt_util.now().replace(second=0, microsecond=0)
    last = now + timedelta(days=360)
    kept = await _call(house, "set_arrival_window", earliest=last - timedelta(hours=2), latest=last)
    assert datetime.fromisoformat(kept["arrival_window"]["latest"]) == last
    for far in (last + timedelta(hours=1), datetime(9999, 12, 31, 23, 59)):
        with pytest.raises(ServiceValidationError) as refused:
            await _call(house, "set_arrival_window", earliest=far - timedelta(hours=2), latest=far)
        assert refused.value.translation_key == "arrival_window_far"
        assert "360" in str(refused.value)
    assert coord.arrival.window.latest == last
    await house.advance(minutes=31)
    assert coord.last_update_success


async def test_a_saved_window_too_far_ahead_is_dropped_when_the_zone_loads(make_house):
    house = await _house(make_house, "us")
    coord = house.coordinator
    state = coord._build_state_dict()
    state["arrival_window"] = {"earliest": "9999-12-31T20:00:00+00:00", "latest": "9999-12-31T23:59:00+00:00"}
    coord._state_persistence.save(state)
    coord._build_state_dict = lambda: state  # what the unload saves
    await _reload(house.hass, house.ca_entry)
    assert house.ca_entry.state is ConfigEntryState.LOADED
    assert (await _call(house, "clear_arrival_window"))["cleared"] is False


async def test_a_linked_room_gets_the_same_limit(make_house):
    house = await _house(make_house, "us")
    sim, room = await _add_zone(house.hass, house, "Office", 66.0, 78.0)
    try:
        await _link(house.hass, room, linked_main_zone=house.ca_entry.entry_id)
        far = dt_util.now() + timedelta(days=361)
        with pytest.raises(ServiceValidationError):
            await _call(house, "set_arrival_window", earliest=far, latest=far + timedelta(hours=1))
        assert house.coordinator.arrival.window is None
    finally:
        await house.hass.config_entries.async_unload(room.entry_id)
        await house.hass.config_entries.async_unload(sim.entry_id)


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize("key", ["comfort_heat", "comfort_cool"])
async def test_a_temperature_that_is_not_a_number_is_refused(make_house, units, key):
    house = await _home(make_house, units=units)
    before = house.ca_entry.data[key]
    for value in (float("nan"), float("inf")):
        with pytest.raises(ServiceValidationError):
            await _set(house, key, value)
    assert house.ca_entry.data[key] == before


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize("saved", [float("nan"), None])  # Home Assistant writes NaN to its storage as null
async def test_a_zone_with_an_unusable_saved_temperature_still_heats(make_house, units, saved):
    house = await _home(make_house, units=units)
    hass, entry = house.hass, house.ca_entry
    hass.config_entries.async_update_entry(entry, data={**entry.data, "comfort_heat": saved})
    await _reload(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    await house.advance(minutes=35)
    assert house.thermostat.mode == "heat" and house.thermostat.setpoint_f == pytest.approx(68.0, abs=0.6)


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize(
    ("hvac", "limits", "safe"),
    [("heat", {"safety_cool": 72.0}, 72.0), ("cool", {"safety_heat": 73.0}, 73.0)],
)
async def test_a_bank_before_a_high_cost_period_stays_inside_the_safe_temperatures(
    make_house, units, hvac, limits, safe
):
    cold = hvac == "heat"
    start = datetime(2026, 1 if cold else 7, 15, 19, 0, tzinfo=UTC)
    opens = start.astimezone(ZoneInfo(ha_time_zone_name() or "UTC")) + timedelta(minutes=50)
    house = await make_house(
        start=start,
        initial_indoor_f=69.0 if cold else 76.0,
        outdoor_f=30.0 if cold else 98.0,
        high_f=38.0 if cold else 101.0,
        low_f=25.0 if cold else 80.0,
        initial_hvac_mode=hvac,
        startup="settled",
        units=units,
        ca_config={
            "wake_time": "00:00:00",
            "sleep_time": "23:59:00",
            "comfort_heat": 68.0,
            "comfort_cool": 77.0,
            **limits,
            "schedules": [
                {
                    "id": "p",
                    "name": "Peak",
                    "days": ["all"],
                    "start": opens.strftime("%H:%M"),
                    "end": (opens + timedelta(hours=2)).strftime("%H:%M"),
                    "cost_tag": "high",
                }
            ],
        },
    )
    seen = []
    for _ in range(9):
        await house.advance(minutes=5)
        seen.append(house.thermostat.setpoint_f)
    assert house.thermostat.mode == hvac
    # it did pre-heat (pre-cool), and up to the safe temperature only (half a thermostat step of rounding)
    assert (max(seen) if cold else min(seen)) == pytest.approx(safe, abs=0.6)
