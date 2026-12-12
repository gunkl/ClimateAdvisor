"""Real-HA tests for Issue #1545: a fireplace or wood stove driven by a "fireplace on" signal.

Occupant story: the household adds its fireplace's smart switch in the zone's Sensors settings, then lights the
fire. Heating holds at the Away temperature, every surface (Status, the status endpoint the dashboard reads) says so
in the same words, and the hold survives a Home Assistant restart in the middle of the fire. When the fire ends the
comfort band returns. Real Home Assistant, the real options flow, coordinator and status view.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor.api import ClimateAdvisorStatusView

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 16, 0, tzinfo=UTC)
SIGNAL = "switch.living_room_fireplace"
ROOM = "sensor.living_room_temperature"


async def _house(make_house, **ca_config):
    return await make_house(
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config=ca_config or None,
    )


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


async def _signal(house, state: str) -> None:
    house.hass.states.async_set(SIGNAL, state, {})
    await house._drain()
    await house.advance(seconds=5)


async def test_the_sensors_settings_save_and_clear_the_fireplace(make_house):
    house = await _house(make_house)
    hass = house.hass
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    assert result["step_id"] == "sensors"
    keys = {str(k) for k in result["data_schema"].schema}
    assert {"fireplace_entity", "fireplace_room_sensor", "fireplace_off_when_away"} <= keys
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"fireplace_entity": SIGNAL, "fireplace_room_sensor": ROOM}
    )
    data = house.ca_entry.data
    assert data["fireplace_entity"] == SIGNAL and data["fireplace_room_sensor"] == ROOM
    assert data["fireplace_off_when_away"] is True  # on by default
    # cleared again: an optional entity left empty is removed, not kept
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    await hass.config_entries.options.async_configure(result["flow_id"], {"fireplace_off_when_away": False})
    data = house.ca_entry.data
    assert "fireplace_entity" not in data and "fireplace_room_sensor" not in data
    assert data["fireplace_off_when_away"] is False


async def test_the_fire_hold_on_every_surface_and_across_a_restart(make_house):
    # Issue #1892: the hold is a per-zone option (default off); this test covers the hold
    house = await _house(make_house, fireplace_entity=SIGNAL, fireplace_heat_hold=True)
    co = house.coordinator
    away_heat = float(co.config.get("setback_heat"))
    await _signal(house, "off")
    assert (await _status(house))["fireplace"]["on"] is False
    await _signal(house, "on")
    assert house.thermostat.mode == "heat" and house.thermostat.setpoint_f == pytest.approx(away_heat, abs=0.6)
    body = await _status(house)
    assert body["current_hold"]["kind"] == "fireplace"
    assert body["current_hold"]["heat"] == pytest.approx(away_heat, abs=0.6)
    assert body["status_code"] == "fireplace_hold"
    assert "fireplace" in body["current_hold"]["text"] and "fireplace" in body["automation_status"]
    assert body["fireplace"]["on"] and body["fireplace"]["hold"] and body["fireplace"]["learning_masked"]
    assert "fireplace" in co.learning_exclusion()
    co._append_occupancy_chart_row("occupancy_change")
    assert co._chart_log.raw_entries()[-1].get("learn_excl") == ["fireplace"]

    await co._async_save_state()
    await house.restart(down_for_seconds=120)
    co = house.coordinator
    assert co._fireplace_session().active and co.automation_engine._fireplace_lock
    assert (await _status(house))["current_hold"]["kind"] == "fireplace"
    assert house.thermostat.setpoint_f == pytest.approx(away_heat, abs=0.6)

    await _signal(house, "off")
    body = await _status(house)
    assert body["current_hold"] is None and body["fireplace"]["on"] is False
    assert house.thermostat.setpoint_f == pytest.approx(float(co.config.get("comfort_heat")), abs=0.6)


async def test_a_zone_without_a_fireplace_reports_none(make_house):
    house = await _house(make_house)
    body = await _status(house)
    assert body["fireplace"] is None
    assert house.coordinator.automation_engine._fireplace_lock is False
