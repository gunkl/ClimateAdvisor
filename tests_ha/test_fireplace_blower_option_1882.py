"""Real-HA test for Issue #1882: switching the fireplace blower off in the middle of a fire.

Occupant story: a fire burns in the living room and Climate Advisor has started the furnace blower to spread its heat.
In this house the blower pulls the heat into cold ducts and the moving air feels cool, so the occupant turns
"Blower Spreads Fire Heat" off in the zone's Sensors settings. The blower Climate Advisor started stops at once, with
no reload; heating still holds at the Away temperature and the house still counts as having a fire. Real Home
Assistant, the real options flow, the entry's update listener, the coordinator and the simulated thermostat.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.climate_advisor.const import DOMAIN as CA_DOMAIN

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 16, 0, tzinfo=UTC)
SIGNAL = "switch.living_room_fireplace"
ROOM = "sensor.living_room_temperature"


async def _sensors_step(house, values: dict) -> None:
    hass = house.hass
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    assert result["step_id"] == "sensors"
    assert "fireplace_blower_circulation" in {str(k) for k in result["data_schema"].schema}
    await hass.config_entries.options.async_configure(result["flow_id"], values)
    await house._drain()


async def test_turning_the_blower_off_mid_fire_stops_climate_advisors_blower_without_a_reload(make_house):
    house = await make_house(
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        fan="hvac_fan",
        # Issue #1892: the heat hold is a per-zone option (default off); this test asserts the hold stays
        ca_config={"fireplace_entity": SIGNAL, "fireplace_room_sensor": ROOM, "fireplace_heat_hold": True},
        extra_states={SIGNAL: "off"},
    )
    hass, entry = house.hass, house.ca_entry
    # When the 5-minute refresh runs just before the startup window ends, startup finishes one refresh cooldown later.
    await house.advance(seconds=15)
    assert not house.coordinator._startup_coalesce_active
    hass.states.async_set(ROOM, "68.0", {"unit_of_measurement": "°F", "device_class": "temperature"})
    await house._drain()
    # a first save of the section as it is (stores the section's defaults), so the second save changes one key only
    fields = {"fireplace_entity": SIGNAL, "fireplace_room_sensor": ROOM, "fireplace_heat_hold": True}
    await _sensors_step(house, fields)
    assert entry.data["fireplace_blower_circulation"] is True  # on by default
    ir.async_delete_issue(hass, CA_DOMAIN, f"reload_needed_{entry.entry_id}")

    hass.states.async_set(SIGNAL, "on", {})
    await house._drain()
    await house.advance(seconds=5)
    away_heat = float(house.coordinator.config.get("setback_heat"))
    assert house.thermostat.setpoint_f == pytest.approx(away_heat, abs=0.6)
    hass.states.async_set(ROOM, "75.0", {"unit_of_measurement": "°F", "device_class": "temperature"})
    await house._drain()
    await house.advance(seconds=5)
    co = house.coordinator
    assert co.fireplace._session.blower_on and house.thermostat.fan_mode == "on"

    await _sensors_step(house, {**fields, "fireplace_blower_circulation": False})
    await house.advance(seconds=5)

    assert house.coordinator is co, "applied live: the zone was not reloaded"
    assert ir.async_get(hass).async_get_issue(CA_DOMAIN, f"reload_needed_{entry.entry_id}") is None
    assert entry.data["fireplace_blower_circulation"] is False
    session = co.fireplace._session
    assert not session.blower_on
    assert house.thermostat.fan_mode != "on"  # Climate Advisor's blower is off
    assert co.automation_engine._fireplace_circulating is False
    # everything else of the fire stays: the hold, the lockout, the learning mask
    assert session.active and co.automation_engine._fireplace_lock
    assert house.thermostat.setpoint_f == pytest.approx(away_heat, abs=0.6)
    assert co.automation_engine.fan_owner.fan_start_runtime_refusal() == "fireplace on"
    assert "fireplace" in co.learning_pause.exclusion()
    # the room stays hot over the next ticks: the blower is not started again
    await house.advance(minutes=15)
    assert house.thermostat.fan_mode != "on" and not co.fireplace._session.blower_on
    assert not session.blower_off_pending, "the blower-off has settled"
