"""Real-HA test for Issue #1892: holding heating at the Away temperature while the fire burns is an option, default off.

Occupant story: the household lights the living-room fire on a cold evening. With "Hold Heating at Away While the Fire
Burns" off (the default, also for a zone set up before the option), heating keeps the comfort temperature, no surface
says heating is held, and the house is still not cooled. The occupant turns the option on in the zone's Sensors
settings in the middle of the fire: heating drops to the Away temperature at once, with no reload. Turned off again,
heating returns to the comfort temperature at once. Real Home Assistant, the real options flow, the entry's update
listener, the coordinator, the status view and the simulated thermostat.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.climate_advisor.api import ClimateAdvisorStatusView
from custom_components.climate_advisor.const import DOMAIN as CA_DOMAIN

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 16, 0, tzinfo=UTC)
SIGNAL = "switch.living_room_fireplace"
KEY = "fireplace_heat_hold"


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


async def _sensors_step(house, values: dict) -> None:
    hass = house.hass
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    assert result["step_id"] == "sensors"
    assert KEY in {str(k) for k in result["data_schema"].schema}
    await hass.config_entries.options.async_configure(result["flow_id"], values)
    await house._drain()


async def _signal(house, state: str) -> None:
    house.hass.states.async_set(SIGNAL, state, {})
    await house._drain()
    await house.advance(seconds=5)


async def test_option_off_heats_normally_mid_fire_and_switching_it_re_plans_at_once(make_house):
    house = await make_house(
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        fan="hvac_fan",
        ca_config={"fireplace_entity": SIGNAL},  # a zone from before the option: no key stored
        extra_states={SIGNAL: "off"},
    )
    hass, entry, co = house.hass, house.ca_entry, house.coordinator
    assert KEY not in entry.data
    comfort_heat = float(co.config.get("comfort_heat"))
    away_heat = float(co.config.get("setback_heat"))
    assert away_heat < comfort_heat - 1.0

    # option off (the default): the fire does not lower heating, and no surface says it is held
    await _signal(house, "on")
    await house.advance(minutes=10)
    assert house.thermostat.mode == "heat" and house.thermostat.setpoint_f == pytest.approx(comfort_heat, abs=0.6)
    body = await _status(house)
    assert body["fireplace"]["on"] is True and body["fireplace"]["hold"] is False
    assert body["fireplace"]["heat_hold_option"] is False
    assert body["current_hold"] is None and body["status_code"] != "fireplace_hold"
    ae = co.automation_engine
    assert (
        ae._fireplace_lock and ae.fan_owner.fan_start_runtime_refusal() == "fireplace on"
    )  # the rest of the fire stays
    assert not ae._zone_capability().cool.available  # cooling waits
    assert "fireplace" in co.learning_pause.exclusion()

    # a first save of the section as it is (stores the section's defaults), so the next saves change one key only
    fields = {"fireplace_entity": SIGNAL}
    await _sensors_step(house, fields)
    assert entry.data[KEY] is False  # off by default
    ir.async_delete_issue(hass, CA_DOMAIN, f"reload_needed_{entry.entry_id}")

    # switched on mid-fire: held at the Away temperature at once, no reload
    await _sensors_step(house, {**fields, KEY: True})
    await house.advance(seconds=5)
    assert house.coordinator is co, "applied live: the zone was not reloaded"
    assert ir.async_get(hass).async_get_issue(CA_DOMAIN, f"reload_needed_{entry.entry_id}") is None
    assert house.thermostat.setpoint_f == pytest.approx(away_heat, abs=0.6)
    body = await _status(house)
    assert body["current_hold"]["kind"] == "fireplace" and body["status_code"] == "fireplace_hold"
    assert body["fireplace"]["hold"] is True

    # switched off again mid-fire: back to the comfort temperature at once
    await _sensors_step(house, {**fields, KEY: False})
    await house.advance(seconds=5)
    assert house.coordinator is co
    assert house.thermostat.setpoint_f == pytest.approx(comfort_heat, abs=0.6)
    body = await _status(house)
    assert body["current_hold"] is None and body["fireplace"]["on"] is True

    await _signal(house, "off")
    assert house.thermostat.setpoint_f == pytest.approx(comfort_heat, abs=0.6)
