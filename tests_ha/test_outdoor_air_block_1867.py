"""Real-HA tests for Issue #1867: the optional "Outdoor air not suitable" entity.

Occupant story: the household makes a template binary sensor that is on while the air quality is poor (or a helper
toggle they flip on a smoky day) and picks it in the zone's Sensors settings. On a cool evening with the window open
Climate Advisor ventilates with the whole-house fan; the entity turns on and Climate Advisor stops its own fan and the
window advice says why. A fan the person started by hand is left running. Unset or unavailable: today's behaviour.
Real Home Assistant, the real options flow (its entity selector), coordinator, engine and status view.

Prove the tests are not vacuous with ``scripts/revert_proof.py origin/main tests_ha/test_outdoor_air_block_1867.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor.api import ClimateAdvisorStatusView

pytestmark = pytest.mark.house

AIR = "binary_sensor.outdoor_air_poor"
_HOUSE = {
    "contacts": ["window"],
    "startup": "settled",
    "profile": "scripted",  # indoor stays put: the only exits are the ones the test causes
    "start": datetime(2026, 7, 15, 9, 0, tzinfo=UTC),
    "initial_indoor_f": 73.0,  # Issue #1872: above mid-band 72.5 F, so the fan start has a cooling need
    "outdoor_f": 65.0,
    "high_f": 70.0,
    "low_f": 55.0,
    "initial_hvac_mode": "cool",
}


async def _steps(house, seconds: float, step: float = 10) -> None:
    for _ in range(int(seconds // step)):
        await house.advance(seconds=step)


async def _house(make_house, *, air: str | None = "off", configured: bool = True, **overrides):
    ca_config = {"fan_min_runtime_per_hour": 0, "sensor_debounce_seconds": 30}
    if configured:
        ca_config["outdoor_air_block_entity"] = AIR
    house = await make_house(fan="whf", ca_config=ca_config, **{**_HOUSE, **overrides})
    if air is not None:
        house.hass.states.async_set(AIR, air, {})
    await _steps(house, 360)  # past the 300 s start-up window
    return house


async def _air(house, state: str) -> None:
    house.hass.states.async_set(AIR, state, {})
    await house._drain()
    await _steps(house, 20)


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


def _ca_fan(house, service: str) -> list:
    return [c for c in house.calls if c.origin.startswith("ca:") and c.domain == "fan" and c.service == service]


async def _ventilating(house) -> None:
    await house.open("window")
    await _steps(house, 90)
    ae = house.coordinator.automation_engine
    assert ae._natural_vent_active and house.fan.is_on, "precondition: Climate Advisor ventilates"


# ── the options flow ──────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("entity", [AIR, "input_boolean.smoky_day", "switch.air_purifier_alarm"])
async def test_the_sensors_settings_accept_an_on_off_entity_and_clear_it(make_house, entity):
    house = await _house(make_house, air=None, configured=False)
    hass = house.hass
    hass.states.async_set(entity, "off", {})
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    assert result["step_id"] == "sensors"
    assert "outdoor_air_block_entity" in {str(k) for k in result["data_schema"].schema}
    await hass.config_entries.options.async_configure(result["flow_id"], {"outdoor_air_block_entity": entity})
    assert house.ca_entry.data["outdoor_air_block_entity"] == entity
    # left empty: removed, not kept (the other optional entities' rule)
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert "outdoor_air_block_entity" not in house.ca_entry.data


async def test_the_sensors_settings_refuse_a_number_sensor(make_house):
    from homeassistant.data_entry_flow import InvalidData

    house = await _house(make_house, air=None, configured=False)
    hass = house.hass
    hass.states.async_set("sensor.airnow_aqi", "42", {})
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "sensors"})
    assert "outdoor_air_block_entity" in {str(k) for k in result["data_schema"].schema}
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"outdoor_air_block_entity": "sensor.airnow_aqi"}
        )
    assert "outdoor_air_block_entity" not in house.ca_entry.data


# ── the behaviour ─────────────────────────────────────────────────────────────────────────────────────────────────


async def test_turning_on_stops_climate_advisors_fan_and_the_advice_says_why(make_house):
    house = await _house(make_house)
    try:
        await _ventilating(house)
        assert (await _status(house))["outdoor_air_block"] is None
        offs = len(_ca_fan(house, "turn_off"))

        await _air(house, "on")
        # the fan started a minute ago: its 5-minute minimum between switching (equipment protection) holds the stop
        # back until then, and the next check after it ends the session (the 5-minute tick at the latest)
        await _steps(house, 600)
        ae = house.coordinator.automation_engine
        assert not ae._natural_vent_active and not house.fan.is_on
        assert len(_ca_fan(house, "turn_off")) == offs + 1
        body = await _status(house)
        assert body["outdoor_air_block"]["fan"] is True
        assert body["outdoor_air_block"]["text"].startswith("Fan not started, no open-window advice")
        card = house.coordinator.status.next_action(
            house.coordinator._current_classification,
            indoor_temp=house.coordinator.readings.indoor_temp(),
            outdoor_temp=house.coordinator._last_outdoor_temp,
            windows_physically_open=True,
            ae=ae,
        )
        assert card.code == "close_windows_outdoor_air"
        assert str(card).startswith("Close the windows") and "outdoor air" in str(card)

        starts = len(_ca_fan(house, "turn_on"))
        await _steps(house, 1800)  # half an hour of ticks and the backstop with the window still open
        assert len(_ca_fan(house, "turn_on")) == starts and not house.fan.is_on
    finally:
        house.fan.close()


async def test_a_fan_started_by_hand_keeps_running(make_house):
    house = await _house(make_house, air="on")
    try:
        await house.open("window")
        await _steps(house, 90)
        ae = house.coordinator.automation_engine
        assert not ae._natural_vent_active and not house.fan.is_on  # the entity holds Climate Advisor's start back
        await house.occupant_presses_fan(True)
        await _steps(house, 20)
        assert ae.fan_owner.override_active
        await _air(house, "off")
        await _air(house, "on")
        await _steps(house, 2400)  # past the manual grace and the 30-minute backstop
        assert house.fan.is_on
        assert not _ca_fan(house, "turn_off")
    finally:
        house.fan.close()


@pytest.mark.parametrize(("configured", "state"), [(False, "on"), (True, "unavailable"), (True, "unknown")])
async def test_unset_or_unreadable_changes_nothing(make_house, configured, state):
    house = await _house(make_house, configured=configured)
    try:
        await _ventilating(house)
        await _air(house, state)
        await _steps(house, 300)
        assert house.coordinator.automation_engine._natural_vent_active and house.fan.is_on
        assert (await _status(house))["outdoor_air_block"] is None
    finally:
        house.fan.close()


# ── Home Assistant's AI assistant (Issue #1864's tools) ───────────────────────────────────────────────────────────


async def _assistant_tools(hass) -> dict:
    from homeassistant.components.llm import async_get_tools
    from homeassistant.setup import async_setup_component

    from tests_ha.test_assistant_helper_1864 import _ctx

    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    result = await async_get_tools(hass, _ctx(), "homeassistant")
    return {t.name: t for t in result.tools if t.name.startswith("climate_advisor__")}


async def test_check_setup_reports_an_unavailable_outdoor_air_entity(make_house):
    from tests_ha.test_assistant_helper_1864 import CHECK, _call

    house = await _house(make_house, air="unavailable")
    tools = await _assistant_tools(house.hass)
    (zone,) = (await _call(house.hass, tools[CHECK])).data["zones"]
    found = [p for p in zone["problems"] if p.get("setting") == "outdoor_air_block_entity"]
    assert len(found) == 1, zone["problems"]
    assert found[0]["kind"] == "entity" and found[0]["status"] == "unavailable"
    assert found[0]["importance"] == "optional" and AIR in found[0]["problem"] and found[0]["what_to_do"]
    await _air(house, "off")  # reporting again: no longer a problem
    (zone,) = (await _call(house.hass, tools[CHECK])).data["zones"]
    assert not [p for p in zone["problems"] if p.get("setting") == "outdoor_air_block_entity"]


async def test_explain_setting_explains_the_outdoor_air_setting(make_house):
    from tests_ha.test_assistant_helper_1864 import EXPLAIN, _call

    house = await _house(make_house)
    tools = await _assistant_tools(house.hass)
    entry = house.ca_entry
    out = (await _call(house.hass, tools[EXPLAIN], setting="outdoor_air_block_entity", zone=entry.title)).data
    assert out["label"] == "Outdoor Air Not Suitable"
    assert "on/off entity" in out["help"].lower() or "template" in out["help"].lower()
    assert "fan you started yourself is left alone" in out["explanation"]
    assert out["zones"] == [{"zone": entry.title, "current_value": AIR}]
    # Issue #1943: the setting links its feature's own section (it linked the Sensors & Fan table before)
    assert "Sensors" in out["where_to_change"] and out["doc"].endswith("#outdoor-air-not-suitable-issue-1867")
    by_label = (await _call(house.hass, tools[EXPLAIN], setting="outdoor air not suitable")).data
    assert by_label["setting"] == "outdoor_air_block_entity"
