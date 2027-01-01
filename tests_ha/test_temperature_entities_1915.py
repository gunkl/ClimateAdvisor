"""Real-HA tests for Issue #1915: the zone's comfort, away, sleep and vacation temperatures as ``number`` entities.

Occupant story: an automation raises the comfortable heating temperature during a child's nap and puts it back
afterwards. The eight entities show what Configure holds, ``number.set_value`` keeps the change for good (the config
entry's own ``comfort_heat`` etc., as Configure writes them), the zone is never reloaded and no "reload needed" notice
appears, the thermostat gets the new temperature at once, and Climate Advisor's own command is not taken for a manual
change. Impossible values are refused with an error the automation sees. A change made in Configure shows on the entity.
Real Home Assistant, the real coordinator, entity platform, options flow and simulated thermostat.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from custom_components.climate_advisor.const import DOMAIN as CA_DOMAIN
from custom_components.climate_advisor.temperature_settings import TEMPERATURE_SETTING_KEYS

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)  # Thursday 14:00, home and awake
_CONFIG = {"wake_time": "06:30:00", "sleep_time": "22:30:00"}


async def _house(make_house, **kwargs):
    return await make_house(
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config={**_CONFIG, **kwargs.pop("ca_config", {})},
        **kwargs,
    )


def _entity_id(house, key: str) -> str:
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(house.hass)
    return next(
        e.entity_id
        for e in er.async_entries_for_config_entry(reg, house.ca_entry.entry_id)
        if e.unique_id == f"{house.ca_entry.entry_id}_{key}"
    )


async def _set(house, key: str, value: float) -> None:
    await house.hass.services.async_call(
        "number", "set_value", {"entity_id": _entity_id(house, key), "value": value}, blocking=True
    )
    await house._drain()


def _reload_notice(house):
    return ir.async_get(house.hass).async_get_issue(CA_DOMAIN, f"reload_needed_{house.ca_entry.entry_id}")


async def test_eight_entities_show_the_configure_values_on_the_zone_device(make_house):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    house = await _house(make_house, ca_config={"comfort_heat": 69.0, "setback_heat": 60.0, "setback_cool": 82.0})
    reg = er.async_get(house.hass)
    for key in TEMPERATURE_SETTING_KEYS:
        entry = reg.async_get(_entity_id(house, key))
        assert entry.entity_category is er.EntityCategory.CONFIG
        assert entry.translation_key == key and entry.has_entity_name
        device = dr.async_get(house.hass).async_get(entry.device_id)
        assert (house.ca_entry.domain, house.ca_entry.entry_id) in device.identifiers
        state = house.state(_entity_id(house, key))
        assert state.attributes["unit_of_measurement"] == "°F"
        assert state.attributes["min"] == 40 and state.attributes["max"] == 95
    assert float(house.state(_entity_id(house, "comfort_heat")).state) == 69.0
    assert house.state(_entity_id(house, "comfort_heat")).name.endswith("Comfortable heating temperature")
    # vacation left blank: the temperatures vacation uses (Away -/+ 3 °F)
    assert "vacation_heat" not in house.ca_entry.data
    assert float(house.state(_entity_id(house, "vacation_heat")).state) == 57.0
    assert float(house.state(_entity_id(house, "vacation_cool")).state) == 85.0


async def test_set_value_saves_applies_at_once_and_is_not_a_manual_change(make_house):
    house = await _house(make_house, ca_config={"comfort_heat": 68.0, "comfort_cool": 75.0})
    co = house.coordinator
    ae = co.automation_engine
    assert house.thermostat.setpoint_f == pytest.approx(68.0, abs=0.6)

    await _set(house, "comfort_heat", 71)

    assert house.ca_entry.data["comfort_heat"] == 71.0  # the key and form Configure writes
    assert house.coordinator is co  # not reloaded
    assert _reload_notice(house) is None
    assert co.config["comfort_heat"] == 71.0
    assert float(house.state(_entity_id(house, "comfort_heat")).state) == 71.0
    await house.advance(seconds=30)
    assert house.thermostat.setpoint_f == pytest.approx(71.0, abs=0.6), "applied now, not at the next 30-minute cycle"
    await house.advance(minutes=20)
    assert not ae._manual_override_active, "Climate Advisor's own command is not a manual change"
    assert house.thermostat.setpoint_f == pytest.approx(71.0, abs=0.6)

    # setting the value already saved writes nothing
    before = dict(house.ca_entry.data)
    await _set(house, "comfort_heat", 71)
    assert dict(house.ca_entry.data) == before


async def test_impossible_values_are_refused_and_nothing_changes(make_house):
    house = await _house(make_house, ca_config={"comfort_heat": 68.0, "comfort_cool": 75.0})
    entity = house.hass.data["number"].get_entity(_entity_id(house, "comfort_heat"))
    before = dict(house.ca_entry.data)

    with pytest.raises(ServiceValidationError) as heat_above_cool:
        await _set(house, "comfort_heat", 75)  # heat at the cooling temperature
    assert heat_above_cool.value.translation_key == "temperature_setting_heat_not_below_cool"
    with pytest.raises(ServiceValidationError):
        await _set(house, "comfort_cool", 66)  # cool below heat
    with pytest.raises(ServiceValidationError):
        await _set(house, "sleep_heat", 30)  # outside the range (Home Assistant's own check)
    with pytest.raises(ServiceValidationError) as out_of_range:
        await entity.async_set_native_value(96.0)  # a direct call skips Home Assistant's check, ours still refuses
    assert out_of_range.value.translation_key == "temperature_setting_out_of_range"

    assert dict(house.ca_entry.data) == before
    assert house.coordinator.config["comfort_heat"] == 68.0


async def test_a_soft_finding_is_saved_and_logged(make_house, caplog):
    import logging

    house = await _house(make_house, ca_config={"comfort_heat": 68.0, "comfort_cool": 75.0})
    with caplog.at_level(logging.WARNING):
        await _set(house, "comfort_cool", 70)  # a 2 °F gap: Configure warns, then saves on a resubmit
    assert house.ca_entry.data["comfort_cool"] == 70.0
    assert any(
        "Configure would warn about" in r.message and "setpoint_band_narrow_warning" in r.message
        for r in caplog.records
    )


async def test_setting_a_blank_vacation_temperature_stores_it(make_house):
    house = await _house(make_house, ca_config={"setback_heat": 60.0})
    await _set(house, "vacation_heat", 55)
    assert house.ca_entry.data["vacation_heat"] == 55.0
    assert float(house.state(_entity_id(house, "vacation_heat")).state) == 55.0
    assert "vacation_cool" not in house.ca_entry.data  # the other side stays blank


async def _setpoints_step(house, values: dict) -> None:
    hass = house.hass
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "setpoints"})
    assert result["step_id"] == "setpoints"
    await hass.config_entries.options.async_configure(result["flow_id"], values)
    await house._drain()


async def test_a_configure_change_updates_the_entity_without_a_reload(make_house):
    house = await _house(make_house, ca_config={"comfort_heat": 68.0, "comfort_cool": 75.0, "sleep_heat": 64.0})
    co = house.coordinator
    data = house.ca_entry.data
    values = {k: data[k] for k in ("comfort_heat", "comfort_cool", "setback_heat", "setback_cool", "sleep_cool")}
    values |= {"sleep_heat": 64.0, "hvac_season": "auto"}
    # a first save of the section as it is (stores the section's defaults), so the next save changes one key only
    await _setpoints_step(house, values)
    ir.async_delete_issue(house.hass, CA_DOMAIN, f"reload_needed_{house.ca_entry.entry_id}")

    await _setpoints_step(house, {**values, "sleep_heat": 63.0})
    assert house.ca_entry.data["sleep_heat"] == 63.0
    assert house.coordinator is co and co.config["sleep_heat"] == 63.0
    assert float(house.state(_entity_id(house, "sleep_heat")).state) == 63.0
    assert _reload_notice(house) is None, "a temperature change in Configure applies live"

    await _setpoints_step(house, {**values, "sleep_heat": 63.0})
    assert _reload_notice(house) is None, "submitting the same setpoints again needs no reload"


async def test_celsius_round_trip_never_drifts(make_house):
    house = await _house(make_house, units="metric", ca_config={"comfort_heat": 70.0, "comfort_cool": 76.0})
    state = house.state(_entity_id(house, "comfort_heat"))
    assert state.attributes["unit_of_measurement"] == "°C"
    assert float(state.state) == pytest.approx(21.11, abs=0.01)

    await _set(house, "comfort_heat", float(state.state))  # the value shown, written back
    assert house.ca_entry.data["comfort_heat"] == 70.0
    await _set(house, "comfort_heat", 21.1)  # as a dashboard shows it, one decimal
    assert house.ca_entry.data["comfort_heat"] == 70.0
    await _set(house, "comfort_heat", 21.5)
    assert house.ca_entry.data["comfort_heat"] == pytest.approx(70.7)
    assert float(house.state(_entity_id(house, "comfort_heat")).state) == 21.5


async def test_the_value_survives_a_restart(make_house):
    house = await _house(make_house)
    await _set(house, "sleep_cool", 73)
    await house.restart()
    assert float(house.state(_entity_id(house, "sleep_cool")).state) == 73.0
    assert house.coordinator.config["sleep_cool"] == 73.0


async def test_a_sleep_temperature_set_at_night_reaches_the_thermostat_at_once(make_house):
    house = await _house(make_house, ca_config={"sleep_heat": 64.0, "sleep_cool": 72.0})
    await house.advance(hours=9)  # 23:05, asleep: the sleep heating temperature is in force
    assert house.thermostat.setpoint_f == pytest.approx(64.0, abs=0.6)
    await _set(house, "sleep_heat", 62)
    await house.advance(seconds=30)
    assert house.thermostat.setpoint_f == pytest.approx(62.0, abs=0.6)
    await house.advance(minutes=20)
    assert not house.coordinator.automation_engine._manual_override_active


async def test_a_manual_change_at_the_thermostat_keeps_its_grace(make_house):
    house = await _house(
        make_house,
        ca_config={"comfort_heat": 68.0, "comfort_cool": 75.0, "override_confirm_seconds": 60},
    )
    engine = house.coordinator.automation_engine
    await house.occupant_sets_thermostat(setpoint_f=72.0)
    await house.advance(minutes=3)
    assert engine._manual_override_active, "precondition: the change was confirmed as an override"
    await _set(house, "comfort_heat", 70)
    await house.advance(seconds=30)
    assert engine._manual_override_active
    assert house.thermostat.setpoint_f == pytest.approx(72.0, abs=0.6), "the occupant's own temperature stays"
