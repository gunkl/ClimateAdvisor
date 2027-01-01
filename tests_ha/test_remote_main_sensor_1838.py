"""Real-HA tests for Issue #1838 (#1353 step 1): the zone's main indoor sensor can be a remote sensor.

Occupant story: a cold afternoon. The thermostat sits in a warm spot and reads above its setpoint, so it never heats;
the zone's main indoor sensor (an averaging helper at the cold end of the room) reads 64 F. With "Main Sensor Location"
set to "Away from the thermostat", Climate Advisor steers the thermostat on the main sensor by day, exactly as the
bedroom sensor is steered at night (#1194). Checked against real Home Assistant, the real coordinator and its timers:

* the loop steps by day on its 1-minute timer, to the +4 F cap and no further;
* the default setting ("At the thermostat") keeps the plain comfort target;
* a restart mid-offset writes nothing inside the startup window, never goes past the cap, and climbs again from the
  plain target;
* two zones: a second zone whose main sensor is its thermostat's own never gets an offset.

Both fan configurations (``whf``, ``hvac_fan``) for the first case.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

pytestmark = pytest.mark.house

_FANS = ["whf", "hvac_fan"]
SIM_DOMAIN = "ca_dev_thermostat_sim"
CA_DOMAIN = "climate_advisor"
ROOM = "sensor.house_room_average"
_HOUSE = {
    "contacts": [],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 14, 0, tzinfo=UTC),  # a winter afternoon, outside the 20:30-06:30 sleep window
    "initial_indoor_f": 72.0,  # the thermostat's own sensor reads above its setpoint (and the first step): satisfied
    "outdoor_f": 30.0,
    "high_f": 38.0,
    "low_f": 22.0,
    "initial_hvac_mode": "heat",
}
_REMOTE = {
    "indoor_temp_source": "sensor",
    "indoor_temp_entity": ROOM,
    "main_sensor_location": "remote",
    "sleep_time": "20:30",
    "wake_time": "06:30",
    "manual_grace_seconds": 3600,
    "override_confirm_seconds": 60,
    "fan_min_runtime_per_hour": 0,
}


def _room(house, f: float) -> None:
    house.hass.states.async_set(ROOM, str(f), {"unit_of_measurement": "°F", "device_class": "temperature"})


async def _seed_room(house) -> None:
    _room(house, 64.0)


async def _cold_afternoon(make_house, fan: str | None = "hvac_fan", **ca):
    house = await make_house(fan=fan, before_ca_setup=_seed_room, ca_config={**_REMOTE, **ca}, **_HOUSE)
    engine = house.coordinator.automation_engine
    plain = engine._remote_target_f
    assert plain is not None, "precondition: CA wrote the day's comfort floor"
    return house, engine, float(plain)


def _ca_setpoints(house, since: int, entity: str | None = None) -> list[float]:
    return [
        c.data["temperature"]
        for c in house.calls[since:]
        if c.origin.startswith("ca:")
        and c.domain == "climate"
        and c.service == "set_temperature"
        and (entity is None or c.data.get("entity_id") in (entity, [entity]))
    ]


def _raises(house, since: int, plain: float, entity: str | None = None) -> list[float]:
    """The offset values CA moved through, in order (above the plain target, repeats collapsed)."""
    steps: list[float] = []
    for w in _ca_setpoints(house, since, entity):
        if w > plain and (not steps or steps[-1] != w):
            steps.append(w)
    return steps


@pytest.mark.parametrize("fan", _FANS)
async def test_the_main_sensor_steers_the_thermostat_by_day_to_the_cap(make_house, fan) -> None:
    house, engine, plain = await _cold_afternoon(make_house, fan)
    first = len(house.calls)
    await house.advance(seconds=75)  # one timer tick
    assert _raises(house, first, plain) == [plain + 2.0], "no daytime step on the remote main sensor"
    await house.advance(minutes=10)  # past the startup wait the first step started
    assert _raises(house, first, plain) == [plain + 2.0, plain + 4.0]
    await house.advance(minutes=30)
    assert _raises(house, first, plain) == [plain + 2.0, plain + 4.0], "stepped past the +4 F cap"
    assert house.thermostat.setpoint_f == plain + 4.0
    body = house.coordinator.automation_engine.steering.remote_offset_state()
    assert body is not None and body.context == "main", "Status must describe the main sensor's offset"


async def test_the_default_setting_keeps_the_plain_comfort_target(make_house) -> None:
    house, engine, plain = await _cold_afternoon(make_house, main_sensor_location="thermostat")
    first = len(house.calls)
    await house.advance(minutes=20)
    assert not _raises(house, first, plain), "the default setting must not steer the thermostat"
    assert house.thermostat.setpoint_f == plain
    assert engine.steering.remote_offset_state() is None


async def test_restart_mid_offset_starts_again_from_the_plain_target(make_house) -> None:
    house, engine, plain = await _cold_afternoon(make_house)
    await house.advance(minutes=7)
    assert house.thermostat.setpoint_f == plain + 4.0, "precondition: the cap is on the thermostat"
    await house.restart(settle=False)
    engine = house.coordinator.automation_engine
    assert engine.steering._remote_offset_f == 0.0, "the loop must start from a clean slate (in-memory state only)"
    mark = len(house.calls)
    await house.advance(seconds=200)  # inside the 300 s startup-coalescing window
    assert not _ca_setpoints(house, mark), "the loop wrote inside the startup-coalescing window"
    _room(house, 64.0)  # a fresh cold report during the window: still silent
    await house.advance(seconds=60)
    assert not _ca_setpoints(house, mark)
    await house.advance(minutes=30)
    writes = _ca_setpoints(house, mark)
    assert writes and writes[0] == plain, f"the first write after the restart must be the plain target: {writes}"
    assert all(plain <= w <= plain + 4.0 for w in writes), f"outside plain..cap after a restart: {writes}"
    assert house.thermostat.setpoint_f == plain + 4.0, "the room is still cold: the loop climbs back to the cap"
    assert not engine._manual_override_active, "the restart was read as the occupant"


async def test_two_zones_only_the_remote_zone_is_steered(make_house) -> None:
    house, engine, plain = await _cold_afternoon(make_house)
    hass = house.hass
    sim2 = MockConfigEntry(
        domain=SIM_DOMAIN,
        title="Upstairs Thermostat",
        data={**house.sim_entry.data, "name": "Upstairs Thermostat"},
    )
    sim2.add_to_hass(hass)
    assert await hass.config_entries.async_setup(sim2.entry_id)
    await hass.async_block_till_done()
    upstairs = next(s.entity_id for s in hass.states.async_all("climate") if s.entity_id != "climate.house_thermostat")
    sim = hass.data[SIM_DOMAIN][sim2.entry_id]["thermostat_entity"]
    from homeassistant.components.climate import HVACMode

    sim._hvac_mode = HVACMode.HEAT
    sim.async_write_ha_state()
    zone2 = MockConfigEntry(
        domain=CA_DOMAIN,
        title="Upstairs",
        version=house.ca_entry.version,
        minor_version=house.ca_entry.minor_version,
        # Same main sensor, but marked as the thermostat's own: this zone must never steer on it.
        data={**house.ca_entry.data, "climate_entity": upstairs, "main_sensor_location": "thermostat"},
        options=dict(house.ca_entry.options),
    )
    zone2.add_to_hass(hass)
    try:
        mark = len(house.calls)
        assert await hass.config_entries.async_setup(zone2.entry_id)
        await house.advance(minutes=12)
        zone2_coord = zone2.runtime_data
        assert zone2_coord.automation_engine.steering.remote_offset_state() is None
        up_plain = zone2_coord.automation_engine._remote_target_f
        assert up_plain is not None, "precondition: zone 2 wrote its comfort floor"
        assert not _raises(house, mark, float(up_plain), upstairs), "zone 2 inherited zone 1's steering"
        assert house.thermostat.setpoint_f == plain + 4.0, "zone 1 still steers on its remote main sensor"
        assert engine.steering.steering_thermostat() == "climate.house_thermostat"
    finally:
        await hass.config_entries.async_unload(zone2.entry_id)
        await hass.config_entries.async_unload(sim2.entry_id)
        await hass.async_block_till_done()
